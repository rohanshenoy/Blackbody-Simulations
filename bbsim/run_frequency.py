"""CLI: solve one frequency headlessly from a config file and export the two CSV tables.

Two phases share one AEDT session: ``prepare_and_solve`` sets up the run design in the job's own project copy and
solves it; ``extract_and_write`` extracts both polarizations into memory, checks them, and only then writes the
CSVs, the manifest and the dataset sidecar (HF-050, HF-052). ``output.schema`` selects the
writer: 2 by default (HF-050), 1 for the 1.0 tables until the ``_v2`` trees pass BBRsim's tree check.

``--from-solved JOB_DIR`` replaces the first phase. A finished job with a manifest and no solve record (or one whose
record is checked, its launch lease released and its dataset complete) is re-exported: its project and
``.aedtresults`` are copied into a new job beside it, the solved run design is opened, and ``extract_and_write``
writes schema 2 from the copy with no solve, under the source manifest's configuration (HF-050). A solve record with
no manifest, or any source under ``--solve-record``, is re-extracted from its record (``run_from_record``) under the
record's configuration and in its schema: every refusal comes before the new job exists, and a config solve is
re-extracted only from a checkout clean at its solve's commit (OR-058).

Every run (HF-057): the code checkout's state is read once before the job starts; the session opens with PyAEDT's
launch timeout, must have opened the job's own copy, and records AEDT's process id and port; AEDT's temp directory is
recorded and, by ``--aedt-temp``, pointed at the job (``bbsim.aedt_temp``); ``main`` owns its log handlers.

A stop (HF-059, HF-058(2)): for the length of ``main`` TERM and USR1 go through ``bbsim.stop``, which raises
``SystemExit(143)`` or ``SystemExit(138)`` and stops the launch scope with no AEDT call. The run marks its stages
(``STOP_STAGES``: a re-extraction from a solve record marks ``copy`` first; the session marks ``launch``, then
``setup``, ``solve``, ``checkpoint`` and ``extraction``), so a stop names where it came. Whenever a stop is recorded,
however the run ends (a stop in the way out of a run that finished included, with stage ``way out``; a passing plan
task's way out begins before its ``done.json`` is written),
``<job>/stopped.json`` records it: {signal, utc, deliveries, stage, interrupted_stage, lease, outcome, evidence,
seconds_used, aedt_temp_restore_skipped, exit_code, solve_record}, the last the run's published solve record {path,
sha256} or null. It is never ``manifest.json``, which ``--from-solved`` takes for a finished job.

The solve record (OR-058, HF-059): once the solve's variations are checked, TERM and USR1 are held across the solve's
checked save and the publication of ``<job>/solved.json`` (``bbsim.solve_record``); then, in stage ``checkpoint``,
the saved ``.aedt`` and its whole ``.aedtresults`` are copied into ``<job>/checkpoint/`` and sealed
(``solve_record.make_checkpoint``), and stage ``extraction`` is marked right after the seal is durable. A record or
seal not published stops the run before extraction with the solve kept (``SolveNotRecorded``).

A re-extraction from a solve record (OR-058, HF-059), ``run_from_record``, is the core both re-extraction routes
share: given the source's receipt and seal as the route read them once, it refuses before any copy what the record,
the configuration and this installation can refuse (``check_record_before_copy``); in stage ``copy``, before any AEDT
session, it publishes the two evidence copies and stages the sealed checkpoint into the new job's empty ``project/``,
verified against the seal (``stage_from_record``); the session's versions must be the record's; the reopen checks run
in stage ``setup`` (``prepare_from_record``); and ``extract_and_write`` marks the reuse in the manifest only
(``solver.solve_record``), so the sidecar's keys are a fresh run's. It never solves, never reads
``<source job>/project/`` and writes nothing in the source.

Plan mode, one job-array task (HF-057, OR-037, OR-045, HF-058): ``--plan PLAN --plan-sha256 HEX [--plan-index N]
[--log-level L]`` and no other option. ``plan_preflight`` checks everything before a job directory or AEDT exists, and
any refusal exits 2: the plan's bytes have the given sha256; the index (by default ``SLURM_ARRAY_TASK_ID``, which must
agree with ``--plan-index``) is a task of the plan; the plan is an ``array_run`` plan of its policy; its code is the
checkout this module was imported from, clean at the plan's commit, with the plan's PyAEDT; the config, project,
mapping record and (production) column-order reference copies have the plan's sha256, the record beside the project
copy confirms the plan's dataset, and the reference fits this checkout's exporter and PyAEDT; the task's config
(``array_plan.task_config`` of the captured config bytes) is the policy's and passes ``check_before_aedt``; its
effective step along l is at most c/(4f) (OR-048) and its recorded lattice is the frozen rectangle's HF-045 lattice
(``array_plan.predict_exit_lattice``); ``SLURM_CPUS_PER_TASK``, when set, is at least the plan's cores;
``PYAEDT_DESKTOP_PORT`` and ``PYAEDT_PROCESS_ID`` are unset; the plan's guard is the shared one, named by
``BBSIM_LICENCE_GUARD``, and an array task runs under its own ``array`` reservation; the job directory does not exist.
The job is ``a<SLURM_ARRAY_JOB_ID>_<index>`` in an array, else ``<default_job_id>_<index>``. ``start.json`` is
written before AEDT starts; ``run_job`` then compares the exit face's lattice with the plan's prediction before the
solve and records the plan block in the manifest; ``bbsim.run_acceptance`` judges the run against its plan; once its
report is written, ``done.json`` records the completion and its verdict, PASS or a deterministic FAIL. The log ends
``done; manifest at <path>`` (exit 0) or ``completed; acceptance FAIL (<rows>); manifest at <path>`` (exit 1); a run
that stops before the report writes no ``done.json`` (exit 1). A launch lease the guard refuses for want of capacity
is named as a refusal; any other guard failure before AEDT starts is named as a fault; under a stop, the guard's
closed lock window is the stop. The array script execs the runner, so plan mode prints the script's former last line
itself, on stdout, as the run's last line: ``== RESULT: PASS`` (exit 0), ``== RESULT: FAIL the runner refused task <i>
before AEDT (exited 2)``, ``== RESULT: FAIL stopped by <SIGTERM|SIGUSR1> in stage <stage> (exit <143|138>; lease
<outcome>)``, or ``== RESULT: FAIL the runner exited <rc> on task <i> (its job's done.json, run.log and array_run.json
say why)``.
"""
from __future__ import annotations

import argparse
import copy
import functools
import hashlib
import json
import logging
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from bbsim import aedt_temp as tempdir
from bbsim import array_plan, dataset_v2, frequency_grid, licence_guard, solve_record, stop
from bbsim.config import RunConfig, build_config, config_to_dict, load_config
from bbsim.dataset_record import REEXPORT_TOOL, build_dataset_record, build_dataset_record_v2, modes_record_v2
from bbsim.dataset_v2 import DatasetV2Error
from bbsim.geometry_spec import is_vacuum, vacuum_refusal
from bbsim.manifest import (REPO_ROOT, EnvironmentState, EnvironmentStateError, build_manifest, environment_state,
                            sha256_file, write_json)
from bbsim.naming import dataset_record_name, frequency_design_name, frequency_label, last_adaptive_solution
from bbsim.paths import JobDirs, create_job_dirs, default_job_id, job_root
from bbsim.sampling import incident_angle_values, incoming_power_w
from bbsim.schema import KEY_COLUMNS
from bbsim.session import DEFAULT_LAUNCH_TIMEOUT_S, active_launch_lease, launch_timeout_setting

log = logging.getLogger("bbsim.run")

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
EXIT_SIGTERM = stop.EXIT_TERM   # 128 + SIGTERM, as a shell reports a process ended by it
STOP_STAGES = ("copy", "launch", "setup", "solve", "checkpoint", "extraction", "build",
               solve_record.DELETE_STAGE)   # the stages a stop can name (HF-059); the last, inside a way out
STOPPED_NAME = "stopped.json"   # in the job: a recorded stop, whatever the ending (HF-059)

# Plan mode (HF-057): the options it takes, the variables that would attach PyAEDT to another desktop, its records
PLAN_MODE_OPTIONS = ("plan", "plan_sha256", "plan_index", "log_level")
ATTACH_VARIABLES = ("PYAEDT_DESKTOP_PORT", "PYAEDT_PROCESS_ID")
START_NAME, DONE_NAME = "start.json", "done.json"
START_SLURM_VARIABLES = ("SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID", "SLURM_JOB_ID", "SLURMD_NODENAME",
                         "SLURM_CPUS_PER_TASK", "SLURM_MEM_PER_NODE", "SLURM_RESTART_COUNT")
SCONTROL_TIMEOUT_S = 30
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DIGITS = re.compile(r"[0-9]+")
_UNSET = object()


def _task_index_arg(text: str) -> int:
    if not _DIGITS.fullmatch(text):
        raise argparse.ArgumentTypeError(f"a task index is a nonnegative integer, got {text!r}")
    return int(text)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Headless HFSS gap simulation for one frequency.")
    p.add_argument("--plan", type=Path, default=None, metavar="PLAN",
                   help="Plan mode (HF-057): run one task of this frozen job-array plan.json; takes --plan-sha256, "
                        "--plan-index and --log-level only, since the plan supplies everything else")
    p.add_argument("--plan-sha256", default=None, metavar="HEX",
                   help="plan mode: the sha256 the submission recorded for the plan (plan.sha256); the plan's bytes "
                        "must have it")
    p.add_argument("--plan-index", type=_task_index_arg, default=None, metavar="N",
                   help="plan mode: the task's index in the plan; by default SLURM_ARRAY_TASK_ID, which must agree "
                        "when both are given")
    p.add_argument("--config", type=Path, default=None,
                   help="TOML run configuration (see configs/); required unless --from-solved")
    p.add_argument("--from-solved", type=Path, default=None, metavar="JOB_DIR",
                   help="Re-extract with no solve, into a new job beside this one (--job-id required): a job with a "
                        "manifest and no solve record is re-exported as schema 2 from a copy of its project and "
                        ".aedtresults; a job with a solve record (solved.json) and no manifest, or any job with "
                        "--solve-record, is re-extracted in its own schema from its sealed checkpoint. The "
                        "configuration is the manifest's or the solve record's, so --config and the overrides below "
                        "are refused (OR-058)")
    p.add_argument("--solve-record", action="store_true",
                   help="with --from-solved: re-extract from the job's solve record and sealed checkpoint, whatever "
                        "manifest the job holds (OR-058)")
    p.add_argument("--solve-record-sha256", default=None, metavar="HEX",
                   help="with --solve-record: the sha256 the submission recorded for the job's solved.json; given "
                        "with --solve-checkpoint-sha256, and a mismatch is refused before anything is copied")
    p.add_argument("--solve-checkpoint-sha256", default=None, metavar="HEX",
                   help="with --solve-record: the sha256 the submission recorded for the job's "
                        "solve_checkpoint.json; given with --solve-record-sha256")
    p.add_argument("--frequency-ghz", type=float, default=None)
    p.add_argument("--cores", type=int, default=None)
    p.add_argument("--output-root", default=None)
    p.add_argument("--project", default=None, help="Prepared .aedt project path")
    p.add_argument("--polarizations", type=int, nargs="+", default=None, choices=[0, 1])
    p.add_argument("--aedt-version", default=None)
    p.add_argument("--job-id", default=None, help="Defaults to slurm<SLURM_JOB_ID> or a UTC timestamp")
    p.add_argument("--column-order-reference", type=Path, default=None, metavar="JSON",
                   help="Schema 2: the exporter column-order reference (HF-041) that the crack1 500 GHz reference "
                        "job keeps as scratch/column_order_reference.json; required by every other schema-2 job")
    p.add_argument("--aedt-temp", default="off", metavar="{off,task,env,TEMPLATE}",
                   help="AEDT's temp directory (HF-057): off leaves it; task points it at <job>/aedt_temp and sets it "
                        "to --aedt-temp-restore at the end; a path holding {job} (the job directory) is task mode "
                        "there; env exports TMPDIR and TMP = <job>/aedt_temp before AEDT starts. Every run records "
                        "what AEDT reported at session start")
    p.add_argument("--aedt-temp-restore", default=None, metavar="PATH",
                   help="task mode: the TempDirectory AEDT is set back to at the end, the host's TempDirectory "
                        "before any plan-mode run, read from AEDT's .cfg by the cluster probe")
    p.add_argument("--aedt-temp-strict", action="store_true",
                   help="task mode: fail the run instead of warning when AEDT does not report the requested "
                        "directory or a temp-directory call raises")
    p.add_argument("--launch-timeout-s", type=float, default=DEFAULT_LAUNCH_TIMEOUT_S,
                   help="seconds PyAEDT waits for AEDT to start (its settings.desktop_launch_timeout)")
    p.add_argument("--log-level", default="INFO")
    args = p.parse_args(argv)
    if not isinstance(logging.getLevelName(args.log_level.upper()), int):
        p.error(f"--log-level {args.log_level!r} is not a logging level")
    if args.plan is not None:
        # Parsed again into a namespace pre-filled with a marker, so an option given at its default value, or
        # abbreviated, is seen as given.
        given = vars(p.parse_args(argv, namespace=argparse.Namespace(**dict.fromkeys(vars(args), _UNSET))))
        others = sorted("--" + dest.replace("_", "-") for dest, value in given.items()
                        if value is not _UNSET and dest not in PLAN_MODE_OPTIONS)
        if others:
            p.error(f"--plan takes only --plan-sha256, --plan-index and --log-level, since the plan supplies "
                    f"everything else (HF-057); drop {', '.join(others)}")
        if args.plan_sha256 is None:
            p.error("--plan needs --plan-sha256, the plan's sha256 the submission recorded")
        if not _SHA256.fullmatch(args.plan_sha256):
            p.error(f"--plan-sha256 must be 64 lowercase hex digits, got {args.plan_sha256!r}")
    elif args.plan_sha256 is not None or args.plan_index is not None:
        p.error("--plan-sha256 and --plan-index belong to --plan")
    if args.solve_record and args.from_solved is None:
        p.error("--solve-record belongs to --from-solved")
    digests = (("--solve-record-sha256", args.solve_record_sha256),
               ("--solve-checkpoint-sha256", args.solve_checkpoint_sha256))
    if (digests[0][1] is None) != (digests[1][1] is None):
        p.error("--solve-record-sha256 and --solve-checkpoint-sha256 are given together, or neither")
    if digests[0][1] is not None:
        if not args.solve_record:
            p.error("--solve-record-sha256 and --solve-checkpoint-sha256 belong to --solve-record")
        for flag, value in digests:
            if not _SHA256.fullmatch(value):
                p.error(f"{flag} must be 64 lowercase hex digits, got {value!r}")
    if not (math.isfinite(args.launch_timeout_s) and args.launch_timeout_s > 0):
        p.error(f"--launch-timeout-s must be a finite number of seconds above 0, got {args.launch_timeout_s!r}")
    try:
        mode, template = tempdir.parse_mode(args.aedt_temp)
        args.temp_settings = tempdir.TempSettings(mode, restore=args.aedt_temp_restore, strict=args.aedt_temp_strict,
                                                  template=template)
    except ValueError as exc:
        p.error(str(exc))
    return args


def overrides_from_args(args: argparse.Namespace) -> dict[str, object]:
    return {
        "solver.frequency_ghz": args.frequency_ghz,
        "solver.cores": args.cores,
        "output.root": args.output_root,
        "project.path": args.project,
        "output.polarizations": args.polarizations,
        "project.aedt_version": args.aedt_version,
    }


def allocation_warning(cores: int, env: Mapping[str, str] | None = None) -> str | None:
    """Message when the configured solver cores disagree with the Slurm allocation, else None."""
    env = os.environ if env is None else env
    allocated = env.get("SLURM_CPUS_PER_TASK")
    if allocated and allocated.isdigit() and int(allocated) != cores:
        return f"solver.cores = {cores} but SLURM_CPUS_PER_TASK = {allocated}; pass --cores to match the allocation"
    return None


def _axis_summary(values, step: float) -> dict[str, float | int]:
    """The emitted far-field grid along one angle: first and last value, point count, step (degrees)."""
    return {"min": float(values[0]), "max": float(values[-1]), "count": int(len(values)), "step": float(step)}



def _setup_logging(logfile: Path, level: str) -> Callable[[], None]:
    """Attach this run's handlers, ``logfile`` (the job's ``logs/run.log``) and the console, to the root logger at
    ``level``, and return the function that removes and closes them and puts the root level back (``main`` calls it on
    the way out). ``logging.basicConfig`` does nothing once the root logger has a handler: under pytest, and in a second
    ``main()`` of one process."""
    root = logging.getLogger()
    previous_level = root.level
    handlers = [logging.FileHandler(logfile), logging.StreamHandler()]
    handlers[0].addFilter(stop.clear_point_filter)     # each main-thread record moves the stop's clear point (HF-059)
    for handler in handlers:
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        root.addHandler(handler)
    root.setLevel(level.upper())

    def remove() -> None:
        for handler in handlers:
            root.removeHandler(handler)
            handler.close()
        root.setLevel(previous_level)

    return remove


@contextmanager
def aedt_messages_on_error(hfss: Any, seen: set[str]) -> Iterator[None]:
    """On an exception in the block, log AEDT's message-manager entries not in ``seen``, then re-raise.

    PyAEDT turns a failed AEDT command into a bare "Failed to execute gRPC AEDT command"; AEDT's reason is
    only in its message manager (HPC step 4, baseline2).
    """
    from bbsim.hfss_setup import aedt_messages

    try:
        yield
    except Exception:
        new = [m for m in aedt_messages(hfss) if m not in seen]
        for message in new or ["(no new AEDT messages)"]:
            log.warning("aedt: %s", message)
        raise


@dataclass(frozen=True)
class StagedProject:
    """The job's own project copy, made before any AEDT session, and what was checked and hashed on the way."""

    source: Path
    source_sha: str
    job_project: Path
    job_sha: str
    recorded_id: str | None
    record: Path | None


@dataclass(frozen=True)
class SolvedContext:
    """What ``prepare_and_solve`` (or a reuse of a solved job) hands to ``extract_and_write``: the extraction context,
    the exit face and its lattice, the names of everything created in the run design, the solve's evidence, and the
    project provenance. ``solve_s`` is None when no solve ran."""

    ctx: Any
    face_geometry: Any
    lattice: Any
    entrance: Any
    exit_face: Any
    solid: dict
    setup: str
    parametric: str
    sphere: str
    grid: Any
    plane_wave: str
    wall_facets: dict | None
    mesh_inherited: Any
    mesh_requested: dict
    variations: list
    messages: list
    solve_s: float | None
    source: Path
    source_sha: str
    job_project: Path
    job_sha: str
    recorded_id: str | None
    record: Path | None
    run_design: str
    versions: dict


@dataclass(frozen=True)
class OpenSession:
    """A run's open AEDT session: the app, the manifest's ``aedt`` {pid, port} and ``aedt_temp`` records,
    ``before_write``, which restores AEDT's temp directory once the run's last AEDT call is made, so the manifest
    records the outcome (HF-057), and ``launch_lease_id``, the session's launch lease (HF-058), with or without a
    stop."""

    hfss: Any
    aedt: dict
    aedt_temp: dict
    before_write: Callable[[], None]
    launch_lease_id: str | None = None


def _positive_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class OpenedProjectRefused(RuntimeError):
    """The session opened a project that is not the job's own copy (``check_open_project``). A ``RuntimeError``, so
    every route that catches one sees it as before; the re-extraction from a solve record takes it, and it alone among
    the session's errors, as a refusal in stage ``setup`` (OR-058)."""


def check_open_project(hfss: Any, job_project: Path) -> dict[str, int | None]:
    """After the session opens, the open project must be the job's own copy (``os.path.samefile``: ``/home`` resolves
    to ``/resnick/home`` on the cluster), or the run stops before anything is set up (``OpenedProjectRefused``).
    Returns the ``aedt`` record: AEDT's process id and gRPC port as PyAEDT reports them (``hfss.desktop_class``), each
    null when PyAEDT gives no positive integer (HF-057)."""
    opened = getattr(hfss, "project_file", None)
    try:
        same = bool(opened) and os.path.samefile(opened, job_project)
    except OSError:
        same = False
    if not same:
        raise OpenedProjectRefused(f"AEDT opened {opened!r}, not the job's own copy {job_project}; nothing was set up")
    desktop = getattr(hfss, "desktop_class", None)
    pid, port = getattr(desktop, "aedt_process_id", None), getattr(desktop, "port", None)
    log.info("AEDT process %r, gRPC port %r, open project %s", pid, port, opened)
    return {"pid": _positive_int(pid), "port": _positive_int(port)}


@contextmanager
def open_session(job_project: Path, design: str, version: str, dirs: JobDirs, temp: tempdir.TempSettings,
                 launch_timeout_s: float, *, cores: int | None) -> Iterator[OpenSession]:
    """The run's one AEDT session (HF-057): in env mode TMPDIR and TMP are exported first; the session starts with
    the launch timeout; the open project is checked to be the job's copy; AEDT's temp directory is recorded and, in
    task mode, pointed at the job and restored on the way out, however the block ends, a stop's excepted (its skipped
    restore is recorded, HF-059). ``cores`` is the solve's, which ansysedt takes through ``ANSYSEM_TASKS_PER_NODE``;
    None for a session that solves nothing (HF-060)."""
    from bbsim.session import aedt_session

    with tempdir.exported_env(temp, dirs.root):
        with aedt_session(job_project, design, version, launch_timeout_s=launch_timeout_s, cores=cores) as hfss:
            aedt = check_open_project(hfss, job_project)
            with tempdir.around_session(hfss, temp, dirs.root) as record:
                _ending.aedt_temp = record      # its restore_skipped, under a stop, goes into stopped.json (HF-059)
                yield OpenSession(hfss=hfss, aedt=aedt, aedt_temp=record,
                                  before_write=functools.partial(tempdir.restore, hfss, temp, record),
                                  launch_lease_id=active_launch_lease())


def is_reference_job(cfg: RunConfig) -> bool:
    """True for the one dataset and frequency that measures the exporter column-order reference itself (HF-041)."""
    return (cfg.project.dataset_id == dataset_v2.REFERENCE_DATASET
            and float(cfg.solver.frequency_ghz) == dataset_v2.REFERENCE_GHZ)


def load_reference(path: Path) -> dict:
    """The column-order reference object (HF-041) from a JSON file, such as the reference job's
    ``scratch/column_order_reference.json``. Its content is validated against the run's versions later."""
    reference = json.loads(Path(path).read_text())
    if not isinstance(reference, dict):
        raise ValueError(f"{path} must hold the column-order reference object, got {type(reference).__name__}")
    return reference


def check_before_aedt(cfg: RunConfig, reference: Mapping | None) -> None:
    """Refuse, from the configuration alone and before any job copy or AEDT session, a run whose output cannot be
    written: under schema 1 a column-order reference (schema 1 neither needs nor applies it); under schema 2
    anything but both polarizations, a declared theta grid without a 90 deg key and one above it (``cell_90`` is
    defined by that band, HF-049 and OR-036), and a missing reference on any job but the reference job (HF-041).
    Under both schemas, first a run with no frequency (solver.frequency_ghz may be absent from a config, for a
    job-array plan to supply; HF-057, OR-047), then an acceptance reference_job that is not an existing directory: the
    job that is to judge this one must exist before a licensed solve (CDX-039)."""
    if cfg.solver.frequency_ghz is None:
        raise ValueError("no frequency: give solver.frequency_ghz in the config or --frequency-ghz; a job-array task "
                         "takes its frequency from its plan (--plan)")
    reference_job = cfg.acceptance.reference_job
    if reference_job is not None and not Path(reference_job).is_dir():
        raise ValueError(f"[acceptance] reference_job {reference_job} is not an existing job directory: the "
                         f"{cfg.acceptance.kind} that is to judge this job needs it (CDX-039)")
    if cfg.output.schema == 1:
        if reference is not None:
            raise ValueError("a column-order reference applies to schema 2 only; this run writes schema 1 "
                             "(output.schema = 1), which neither requires nor applies it")
        return
    if sorted(cfg.output.polarizations) != [0, 1]:
        raise DatasetV2Error(f"schema 2 needs both polarizations (output.polarizations = [0, 1]), got "
                             f"{list(cfg.output.polarizations)}; a one-polarization diagnostic writes schema 1")
    exc = cfg.excitation
    theta_values = incident_angle_values(exc.theta_lower_deg, exc.theta_upper_deg, exc.theta_step_deg)
    try:
        dataset_v2.cell_90_band_deg(theta_values)
    except DatasetV2Error as err:
        raise DatasetV2Error(f"schema 2: {err}; a diagnostic without that key writes schema 1") from err
    if reference is None and not is_reference_job(cfg):
        raise DatasetV2Error(
            f"schema 2 needs the column-order reference (--column-order-reference JSON): only "
            f"{dataset_v2.REFERENCE_DATASET} at {dataset_v2.REFERENCE_GHZ:g} GHz measures its own, and "
            f"{cfg.project.dataset_id} at {float(cfg.solver.frequency_ghz):g} GHz must embed that one (HF-041)")
    if reference is None:
        # The reference job measures its two cases at fixed keys; a grid without them would fail after the solve.
        phi_values = incident_angle_values(exc.phi_lower_deg, exc.phi_upper_deg, exc.phi_step_deg)
        missing = [(phi, theta) for _, phi, theta in dataset_v2.REFERENCE_CASES
                   if not (np.any(np.abs(phi_values - phi) <= 1e-9) and np.any(np.abs(theta_values - theta) <= 1e-9))]
        if missing:
            raise DatasetV2Error(f"the column-order reference job needs the keys (phi, theta) = "
                                 f"{[c[1:] for c in dataset_v2.REFERENCE_CASES]} deg in its grid; missing {missing}")
    if reference is not None and not isinstance(reference, Mapping):
        raise DatasetV2Error(f"the column-order reference must be an object, got {type(reference).__name__}")


def stage_project(cfg: RunConfig, dirs: JobDirs, *, require_record: bool = False) -> StagedProject:
    """Check the config's dataset_id against the record beside the prepared project, then copy the project into the
    job directory; both before any AEDT session, which opens the copy. A single run only warns when no record
    confirms the dataset; ``require_record`` (a plan's task) refuses then (HF-057)."""
    from bbsim.mapping import recorded_dataset_id

    source = cfg.project.path
    if not source.is_file():
        raise FileNotFoundError(f"prepared project not found: {source}")
    # The run config names the dataset; the record beside the project says which dataset its design is.
    recorded_id, record = recorded_dataset_id(source, cfg.project.design, cfg.geometry.object)
    if recorded_id is not None and recorded_id != cfg.project.dataset_id:
        raise ValueError(f"config dataset_id {cfg.project.dataset_id!r} disagrees with {record}, which gives "
                         f"{recorded_id!r} for design {cfg.project.design!r} object {cfg.geometry.object!r}")
    if recorded_id is None:
        why = (f"{record} has no entry for {cfg.project.design}/{cfg.geometry.object}" if record
               else f"no .mapping.json or .build.json beside {source}")
        if require_record:
            raise ValueError(f"dataset_id {cfg.project.dataset_id!r} not confirmed: {why}; a job-array task runs only "
                             "a project its frozen record confirms (HF-057)")
        log.warning("dataset_id %r not confirmed: %s", cfg.project.dataset_id, why)
    job_project = dirs.project / source.name
    shutil.copy2(source, job_project)
    return StagedProject(source=source, source_sha=sha256_file(source), job_project=job_project,
                         job_sha=sha256_file(job_project), recorded_id=recorded_id, record=record)


def run_job(cfg: RunConfig, dirs: JobDirs, job_id: str, reference: dict | None = None, *,
            aedt_temp: tempdir.TempSettings | None = None, launch_timeout_s: float = DEFAULT_LAUNCH_TIMEOUT_S,
            environment: EnvironmentState | None = None, expected_lattice: Mapping | None = None,
            plan_record: Mapping | None = None) -> Path:
    """One frequency: stage the project, open one AEDT session, solve, extract both polarizations, write.

    ``reference`` is the column-order reference object every schema-2 job but the reference job embeds. ``aedt_temp``
    (default off) and ``launch_timeout_s`` set the session (HF-057); ``environment`` is the code checkout's state,
    read here before anything is copied when the caller has not read it. A job-array task (plan mode) also gives
    ``expected_lattice``, its plan's predicted exit lattice, which the exit face must give before the solve, and
    ``plan_record`` {path, sha256, index}, the manifest's ``plan`` block; it runs only a project its record
    confirms.

    The solve is recorded before extraction (OR-058): ``prepare_and_solve`` publishes ``<job>/solved.json`` under the
    signal hold and seals the checkpoint. A record or seal not published raises ``SolveNotRecorded`` once the session
    has exited, after the run log names the failed step, the launch lease as the session left it and the kept solve;
    a stop that ends the run with the record published and no seal (at the hold's lift, or in stage checkpoint) logs
    the same line, its exit unchanged; a check after the sealed solve that fails names the record and the route that
    re-extracts it."""
    from bbsim.session import aedt_versions

    t_start = time.perf_counter()
    check_before_aedt(cfg, reference)
    environment = environment_state(REPO_ROOT) if environment is None else environment
    temp = tempdir.TempSettings() if aedt_temp is None else aedt_temp
    staged = stage_project(cfg, dirs, require_record=plan_record is not None)
    recorded: dict[str, Any] = {}
    lease_id: str | None = None
    try:
        with open_session(staged.job_project, cfg.project.design, cfg.project.aedt_version, dirs, temp,
                          launch_timeout_s, cores=cfg.solver.cores) as session:
            lease_id = session.launch_lease_id
            hfss = session.hfss
            if cfg.output.schema == 2:
                # A stale or unreadable version would stop the run after its licensed solve; it costs seconds here.
                _check_versions_for_reference(reference, aedt_versions(hfss))
            record_solve = functools.partial(_solve_recorder, cfg, dirs, job_id, environment=environment,
                                             session=session, reference=reference, plan_record=plan_record,
                                             recorded=recorded)
            solved = prepare_and_solve(cfg, dirs, job_id, hfss, staged, expected_lattice=expected_lattice,
                                       record_solve=record_solve)
            try:
                return extract_and_write(cfg, dirs, job_id, hfss, solved, t_start, reference, None,
                                         environment=environment, session=session, plan_record=plan_record)
            except Exception:
                # The licensed solve is saved in the job's copy and sealed in its checkpoint, and nothing here removes
                # either; say so, so that a failed check after it never ends in deleting the job and solving again.
                log.error(solved_project_kept_message(solved.job_project, record=recorded.get("receipt"), sealed=True,
                                                      plan=plan_record is not None))
                raise
    except SolveNotRecorded as exc:
        # After the session's own way out, so the lease is named as that left it (OR-058, HF-058(2)).
        log.error(solved_project_kept_message(staged.job_project, record=recorded.get("receipt"),
                                              failure=exc.failure, lease=_lease_text(lease_id)))
        raise
    except SystemExit:
        # A stop taken at the hold's lift (stage solve) or in stage checkpoint, with the receipt published: the stop's
        # own line and stopped.json do not say where the kept solve is (OR-058). Judged by the stop's own stage, since
        # the seal's durability marks stage extraction before prepare_and_solve returns. The exit goes on unchanged.
        current = stop.current()
        if (current is not None and recorded.get("receipt") is not None
                and current.stage in ("solve", solve_record.CHECKPOINT_STAGE)):
            try:
                log.error(solved_project_kept_message(
                    staged.job_project, record=recorded["receipt"], lease=_lease_text(lease_id),
                    failure=f"a stop ({current.signal}, stage {current.stage}) ended the run before its checkpoint "
                            "was sealed"))
            except Exception:  # noqa: BLE001 - the line is informational; the stop's exit must not change
                pass
        raise


class SolveNotRecorded(RuntimeError):
    """The solve finished and its save returned True, but its solve record or its sealed checkpoint was not published
    (OR-058): the run stops before extraction with the solve kept, saved, its recovery unverified. ``failure`` names
    the failed step and its cause; no full rerun is implied."""

    def __init__(self, failure: str):
        super().__init__(f"{failure}; the solve is saved and kept, its recovery is unverified, and nothing was "
                         "extracted")
        self.failure = failure


def solved_project_kept_message(job_project: Path, *, record: Mapping[str, Any] | None = None, sealed: bool = False,
                                plan: bool = False, failure: str | None = None, lease: str | None = None) -> str:
    """The run log's line when the run stops after a finished solve: it names the solved project and its solution
    folder, which stay in the job, and its solve record, or says there is none (OR-058).

    - ``failure`` (the record or the seal not published, or a stop before the seal): the solve was saved but its
      recovery is unverified; the line names the failed step, the record if one was published, a record or seal on
      disk whose publication did not complete, the launch lease (``lease``, as the session left it) and says not to
      solve it again, recommending no rerun: what follows is the operator's call.
    - ``sealed`` (a check after the sealed solve failed): the record ``record`` {path, sha256} and the sealed
      checkpoint, and the route that re-extracts from them: for a config run (``plan`` False) the re-extraction's
      options, for an array task (``plan``) the assembler's report, which prints its line."""
    job = job_project.parent.parent
    project = (f"the solved project {job_project} and its solution folder {job_project.with_suffix('.aedtresults')} "
               "are kept")
    receipt = record["path"] if record else str(job / solve_record.RECEIPT_NAME)
    if failure is not None:
        seal = job / solve_record.SEAL_NAME
        if record and os.path.lexists(seal):
            what = (f"with its solve record {record['path']} (sha256 {record['sha256']}) and a seal {seal} whose "
                    "publication did not complete")
        elif record:
            what = f"with its solve record {record['path']} (sha256 {record['sha256']}) but no sealed checkpoint"
        elif os.path.lexists(receipt):
            what = f"with a solve record {receipt} whose publication did not complete, and no sealed checkpoint"
        else:
            what = f"and there is no solve record ({solve_record.RECEIPT_NAME} was not published)"
        return (f"the solve finished and was saved, but {failure}, so its recovery is unverified: {project}, {what}; "
                f"launch lease {lease or 'none'}; nothing was extracted; do not delete this job (move it aside) and do "
                "not solve it again: what follows is the operator's call")
    if not sealed:
        return (f"the solve finished but a check after it failed: {project}, and there is no solve record; do not "
                "delete this job (move it aside), because a re-extraction can reuse the solve instead of solving again")
    kept = (f"the solve finished but a check after it failed: {project}, with its solve record {receipt} and its "
            f"sealed checkpoint {job / solve_record.CHECKPOINT_DIR} (seal {job / solve_record.SEAL_NAME}); do not "
            "delete this job (move it aside): ")
    if plan:
        return kept + ("the assembler's report gives this task's re-extraction line, which reuses the solve instead "
                       "of solving again")
    return kept + (f"a re-extraction from the record reuses the solve instead of solving again: --from-solved {job} "
                   "--solve-record --job-id <new-id>")


def _lease_text(lease_id: str | None) -> str:
    """The launch lease as a kept-solve line names it, read from the job's guard once the session has exited: its id,
    state and outcome; ``none`` without one."""
    if lease_id is None:
        return "none (this session held no launch lease)"
    try:
        lease = licence_guard.read_lease(os.environ.get(licence_guard.GUARD_ENV) or "", lease_id)
    except Exception as exc:  # noqa: BLE001 - named in the line; the run's own failure is what it raises
        return f"{lease_id} (its record could not be read: {type(exc).__name__}: {exc})"
    return f"{lease_id} {lease.get('state')} (outcome {lease.get('outcome')})"


def _project_block(cfg: RunConfig, solved: SolvedContext) -> dict[str, Any]:
    """The ``project`` block, the same in the manifest and the solve record (OR-058): ``job_copy`` the job's copy as
    staged, never resolved."""
    return {"source_path": str(solved.source), "source_sha256": solved.source_sha, "job_copy": str(solved.job_project),
            "dataset_id_record": {"path": str(solved.record) if solved.record else None,
                                  "dataset_id": solved.recorded_id},
            "job_copy_sha256_before_run": solved.job_sha, "base_design": cfg.project.design,
            "run_design": solved.run_design}


def _reference_block(cfg: RunConfig, reference: Mapping | None) -> dict[str, Any] | None:
    """The solve record's ``column_order_reference``: null for schema 1; ``reference`` with nulls for the reference
    job, which measures its own; ``shared_exporter`` with the supplied object's source job and the sha256 of its
    canonical JSON (keys sorted, compact) otherwise (OR-058, HF-041)."""
    if cfg.output.schema != 2:
        return None
    if reference is None:
        return {"method": "reference", "source_job": None, "object_sha256": None}
    canonical = json.dumps(reference, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"method": "shared_exporter", "source_job": reference.get("source_job"),
            "object_sha256": hashlib.sha256(canonical).hexdigest()}


def _launch_scope(lease_id: str | None) -> dict[str, Any]:
    """The launch lease's recorded scope identity {began_utc, launcher, boot_id}, read from the job's guard without
    its lock, for the solve record (OR-058). Nulls, with a warning, when the session holds no lease or its record
    cannot be read: the record then fails the source lease check, and the run goes on."""
    nulls = {"began_utc": None, "launcher": None, "boot_id": None}
    if lease_id is None:
        log.warning("solve record: the session holds no launch lease, so the record names no launch scope and cannot "
                    "pass the source lease check (HF-058(2))")
        return nulls
    try:
        return solve_record.launch_scope_identity(
            licence_guard.read_lease(os.environ.get(licence_guard.GUARD_ENV) or "", lease_id))
    except Exception as exc:  # noqa: BLE001 - the record names no scope; the run goes on (OR-058)
        log.warning("solve record: launch lease %s could not be read (%s: %s), so the record names no launch scope",
                    lease_id, type(exc).__name__, exc)
        return nulls


def solve_receipt(cfg: RunConfig, dirs: JobDirs, job_id: str, solved: SolvedContext, *,
                  environment: EnvironmentState, session: OpenSession, reference: Mapping | None,
                  plan_record: Mapping | None) -> dict[str, Any]:
    """The solve record (OR-058): ``<job>/solved.json``'s fields, with ``created_utc`` and ``solve.saved_utc`` left to
    the publication. The blocks the manifest also has keep its names and nesting, so a reader of a manifest reads a
    record unchanged. Built from what the run holds before the signal hold: no AEDT call, and the launch lease's scope
    is read here, so the hold covers only the save and the publication. Every value is a plain snapshot
    (``solve_record.plain_data``), equal to what the manifest writes: the values read from AEDT include PyAEDT's live
    mesh settings, which are never deep-copied or written through."""
    ctx, lattice, grid, freq = solved.ctx, solved.lattice, solved.grid, cfg.solver.frequency_ghz
    return solve_record.plain_data({
        "schema": solve_record.SCHEMA,
        "created_utc": None,
        "git_commit": environment.commit,
        "environment_state": environment.record(),
        "config": config_to_dict(cfg),
        "plan": None if plan_record is None else {"path": str(plan_record["path"]), "sha256": plan_record["sha256"],
                                                  "index": plan_record["index"]},
        "job": {"id": job_id, "root": str(dirs.root), "solve_time_s": solved.solve_s},
        "project": _project_block(cfg, solved),
        "geometry": {"object": cfg.geometry.object, "units": "mm", "material": solved.solid["material"]},
        "excitation": {"plane_wave": solved.plane_wave, "ei_v_per_m": cfg.excitation.ei_v_per_m,
                       "incident_phi_deg": ctx.phi_values.tolist(), "incident_theta_deg": ctx.theta_values.tolist(),
                       "polarizations": list(cfg.output.polarizations), "incoming_power_w": ctx.incoming_power_w},
        "solver": {"setup": solved.setup, "parametric_sweep": solved.parametric, "solution": ctx.solution,
                   "frequency_label": frequency_label(freq), "max_delta_e": cfg.solver.max_delta_e,
                   "max_passes": cfg.solver.max_passes, "cores": cfg.solver.cores,
                   "initial_mesh_settings": {"requested": solved.mesh_requested,
                                             "inherited_from_base_design": solved.mesh_inherited},
                   "wall_facets": solved.wall_facets,
                   "solved_variations": list(solved.variations)},
        "far_field": {"sphere": solved.sphere, "theta_step_deg": grid.theta_step_deg,
                      "phi_step_deg": grid.phi_step_deg, "points_per_angle": grid.points_per_angle},
        "exit_field": {"grid": lattice.axis_record() if lattice is not None else None,
                       "step_mm": list(lattice.step_mm) if lattice is not None else None,
                       "lattice_points": lattice.lattice_points if lattice is not None else None},
        "column_order_reference": _reference_block(cfg, reference),
        "versions": solved.versions,
        "aedt": session.aedt,
        "aedt_temp": session.aedt_temp,
        "lease": session.launch_lease_id,
        "launch_scope": _launch_scope(session.launch_lease_id),
        "host": socket.gethostname(),
        "slurm": {name: os.environ.get(name) for name, _, _ in solve_record.SLURM_FIELDS},
        "solve": {"saved_utc": None},
        "checkpoint": {"seal": solve_record.SEAL_NAME},
    })


def _solve_recorder(cfg: RunConfig, dirs: JobDirs, job_id: str, solved: SolvedContext, *,
                    environment: EnvironmentState, session: OpenSession, reference: Mapping | None,
                    plan_record: Mapping | None, recorded: dict) -> Callable[[str], None]:
    """``prepare_and_solve``'s ``record_solve``: builds the receipt before the signal hold and returns the publication,
    which the hold covers. Given the time the solve's save returned True, the publication sets ``solve.saved_utc`` and
    ``created_utc``, publishes ``<job>/solved.json`` exclusively and durably, sets ``recorded["receipt"]`` and
    ``stopped.json``'s ``solve_record`` to {path, sha256}, and logs the receipt line (OR-058)."""
    receipt = solve_receipt(cfg, dirs, job_id, solved, environment=environment, session=session,
                            reference=reference, plan_record=plan_record)
    path = dirs.root / solve_record.RECEIPT_NAME

    def publish(saved_utc: str) -> None:
        receipt["solve"]["saved_utc"] = saved_utc
        receipt["created_utc"] = _utc_now()
        sha = solve_record.publish_json(path, receipt)
        recorded["receipt"] = {"path": str(path), "sha256": sha}
        _ending.solve_record = dict(recorded["receipt"])
        log.info("solve record %s written (sha256 %s)", path, sha)

    return publish


def _require_vacuum(solid: Mapping[str, Any]) -> None:
    """CDX-029: the sidecar declares vacuum-guide cutoffs and BBRsim refuses any other material (BBR025), so a gap
    solid that is not vacuum is refused under both schemas before the solve or any extraction. The material is
    never relabelled."""
    if not is_vacuum(solid["material"]):
        raise RuntimeError(f"gap solid {solid['name']!r}: {vacuum_refusal(solid['material'])}")


def _require_v2_exit_normal(cfg: RunConfig, exit_face: Any) -> None:
    """Schema 2: exit_flux integrates ScalarZ of Re S, which is the flux Re S.n (HF-039(1), CDX-009) only on an exit
    face whose outward normal is +z; any other pose is refused, a pose the config leaves unchecked included."""
    if tuple(exit_face.outward_normal) != (0.0, 0.0, 1.0):
        raise DatasetV2Error(
            f"schema 2 stores the exit flux Integrate(ScalarZ(Re S)), which is Re S.n only when the exit face's "
            f"outward normal is (0, 0, 1) (pose canonical-z); exit face {exit_face.id} has outward normal "
            f"{list(exit_face.outward_normal)} (config pose {cfg.geometry.pose!r})")


def _require_v2_lattice(cross_section: Mapping, lattice: Any) -> None:
    """Schema 2: the quadrature weights and the modes need a rectangle or a disc on the manual exit lattice."""
    shape = cross_section["shape"]
    if shape not in dataset_v2.QUADRATURE_BY_SHAPE or lattice is None:
        raise DatasetV2Error(f"schema 2 needs a rectangle or disc exit cross-section on the manual exit lattice "
                             f"(quadrature weights, modes); got {shape!r}"
                             + ("" if lattice is not None else " without a lattice"))


def _require_v2_exit_face(cfg: RunConfig, solved: SolvedContext) -> None:
    """Both schema-2 exit-face checks on a solved context, whichever path built it (fresh solve or --from-solved)."""
    _require_v2_exit_normal(cfg, solved.exit_face)
    _require_v2_lattice(solved.face_geometry.cross_section, solved.lattice)


def _check_versions_for_reference(reference: Mapping | None, versions: Mapping[str, Any]) -> None:
    """Schema 2: the reference job's versions must be evidence; a supplied reference must match them (HF-041)."""
    aedt, pyaedt = versions.get("aedt"), versions.get("pyaedt")
    if reference is None:
        dataset_v2.check_versions(aedt, pyaedt)
    else:
        dataset_v2.check_reference_compatible(dict(reference), aedt, pyaedt, REPO_ROOT)


def lattice_record(expected: Mapping) -> tuple[list[float], list[float], list[float], list[int]]:
    """A plan task's lattice record (``array_plan.predict_exit_lattice``'s) as its bounds, steps and node counts along
    x_e, y_e and z_e; ``ValueError`` for a record that is not a lattice."""
    try:
        lo, hi, step = ([float(v) for v in expected[name]] for name in ("lo_mm", "hi_mm", "step_mm"))
        counts = list(expected["counts"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"the plan's lattice {expected!r} is not a lattice record ({exc})") from None
    if not (len(lo) == len(hi) == len(step) == len(counts) == 3 and all(type(c) is int for c in counts)):
        raise ValueError(f"the plan's lattice {expected!r} does not give three bounds, steps and node counts")
    return lo, hi, step, counts


def _require_expected_lattice(face_geometry: Any, lattice: Any, expected: Mapping) -> None:
    """Plan mode (HF-057): the exit face as AEDT describes it, before the solve, must be a rectangle whose HF-045
    lattice is the one the plan predicted from the frozen geometry; otherwise nothing is solved."""
    problems = []
    shape = face_geometry.cross_section.get("shape")
    if shape != "rectangle":
        problems.append(f"the exit cross-section is {shape!r}, and the plan predicts a rectangle")
    if lattice is None:
        problems.append("the run exports no manual lattice")
    else:
        try:
            plan = lattice_record(expected)
        except ValueError as exc:
            problems.append(str(exc))
        else:   # the array_run check's exit_grid row compares the declared lattice with the plan's the same way
            problems += array_plan.lattice_problems("the exit face's lattice", lattice.lo_mm, lattice.hi_mm,
                                                    lattice.step_mm, lattice.counts, *plan)
    if problems:
        raise RuntimeError("the exit face's lattice is not the plan's prediction from the frozen geometry, so nothing "
                           "is solved (HF-057): " + "; ".join(problems))
    log.info("exit lattice %s is the plan's prediction", " x ".join(str(n) for n in lattice.counts))


def prepare_and_solve(cfg: RunConfig, dirs: JobDirs, job_id: str, hfss: Any, staged: StagedProject, *,
                      expected_lattice: Mapping | None = None,
                      record_solve: Callable[[SolvedContext], Callable[[str], None]] | None = None) -> SolvedContext:
    """Set up the run design in the open job copy as the legacy script did, check what can be checked before the
    solve, solve, and verify that every requested polarization was solved. Returns what extraction needs.

    ``staged`` is ``stage_project``'s result: the copy that ``hfss`` opened, made and hashed before the session.
    ``expected_lattice`` (plan mode) is the plan's predicted exit lattice, which the face's must equal before the
    solve (HF-057).

    ``record_solve`` (``run_job``'s; OR-058, HF-059), given the solve's context, builds the solve record and returns
    its publication, which takes the time the save returned True. With it, once the variations are checked: TERM and
    USR1 are held (``licence_guard.hold_stop_signals``) across the solve's checked save and the record's publication,
    and a stop in between is taken when the hold is lifted, the original exception kept; a refused save publishes
    nothing; then, in stage ``checkpoint``, ``solve_record.make_checkpoint`` copies and seals the saved project and
    marks stage ``extraction`` right after the seal's parent fsync. A record or seal not published raises
    ``SolveNotRecorded`` (the copy is never retried). Without it, the solve is saved and nothing is recorded."""
    from bbsim.extract import ExtractionContext, describe_exit_face, exit_grid
    from bbsim.geometry import create_exit_coordinate_system, create_exit_face_list, select_faces
    from bbsim.hfss_setup import (
        EXIT_CS,
        EXIT_FACE_LIST,
        add_exit_flux_expression,
        add_outgoing_power_expression,
        aedt_messages,
        assign_radiation_boundaries,
        assign_wall_facets,
        clear_boundaries_and_excitations,
        create_plane_wave,
        create_setup_and_polarization_sweep,
        initialize_variables,
        insert_far_field_sphere,
        missing_polarizations,
        reset_initial_mesh_settings,
        save_project,
        set_total_fields,
        solve,
        solved_variations,
    )
    from bbsim.inventory import object_record
    from bbsim.session import aedt_versions

    stop.mark_stage("setup")
    job_project = staged.job_project
    freq = cfg.solver.frequency_ghz
    run_design = frequency_design_name(cfg.project.design, freq)
    exc = cfg.excitation
    phi_values = incident_angle_values(exc.phi_lower_deg, exc.phi_upper_deg, exc.phi_step_deg)
    theta_values = incident_angle_values(exc.theta_lower_deg, exc.theta_upper_deg, exc.theta_step_deg)

    versions = aedt_versions(hfss)
    log.info("versions: %s", versions)
    if cfg.project.design not in hfss.design_list:
        raise RuntimeError(f"design {cfg.project.design!r} not in {job_project}; designs: {list(hfss.design_list)}")
    if run_design in hfss.design_list:
        raise RuntimeError(f"design {run_design!r} already exists in the job copy")
    hfss.set_active_design(cfg.project.design)
    hfss.duplicate_design(run_design)
    if hfss.design_name != run_design:
        hfss.set_active_design(run_design)
    if hfss.modeler.model_units != "mm":
        raise RuntimeError(f"model units are {hfss.modeler.model_units!r}; the configuration assumes mm")
    # duplicate_design copies the base design's global mesh settings (manual 0.1 mm model resolution in the
    # GUI-made base designs); the legacy script solved a fresh design with Auto. Restore the reference settings.
    mesh_inherited, mesh_requested = reset_initial_mesh_settings(hfss)
    log.info("initial mesh settings reset to %s (inherited: %s)", mesh_requested, mesh_inherited)
    wall_facets = None
    if cfg.solver.wall_normal_deviation_deg is not None:
        wall_facets = assign_wall_facets(hfss, cfg.geometry.object, cfg.solver.wall_normal_deviation_deg)
        log.info("wall facets: %s", wall_facets)

    # Same order as legacy main(): variables, faces/boundaries, exit CS, calculator, setup, sphere, plane wave.
    clear_boundaries_and_excitations(hfss)
    entrance, exit_face = select_faces(hfss, cfg.geometry)
    if cfg.output.schema == 2:
        _require_v2_exit_normal(cfg, exit_face)   # before the solve; extract_and_write checks again
    solid = object_record(hfss, cfg.geometry.object)
    _require_vacuum(solid)
    log.info("entrance face %s, exit face %s, material %s", entrance, exit_face, solid["material"])
    initialize_variables(hfss, exc.ei_v_per_m)
    create_exit_face_list(hfss, exit_face, name=EXIT_FACE_LIST)
    assign_radiation_boundaries(hfss, entrance, exit_face)
    create_exit_coordinate_system(hfss, exit_face, cfg.geometry.exit_cs_x, cfg.geometry.exit_cs_y, name=EXIT_CS)
    # add_outgoing_power_expression clears every named expression, so the flux is added after it.
    add_outgoing_power_expression(hfss)
    add_exit_flux_expression(hfss)
    setup, parametric = create_setup_and_polarization_sweep(hfss, freq, cfg.solver.max_delta_e, cfg.solver.max_passes)
    sphere, grid = insert_far_field_sphere(hfss, cfg.far_field, freq)
    plane_wave = create_plane_wave(hfss, entrance, exc, freq)
    set_total_fields(hfss)

    # The export lattice needs only geometry: describe the exit face before the licensed solve, so a
    # geometry problem costs seconds rather than a solve.
    ctx = ExtractionContext(
        frequency_ghz=freq, solution=last_adaptive_solution(freq), sphere_name=sphere,
        phi_values=phi_values, theta_values=theta_values, grid=grid, exit_field=cfg.exit_field,
        exit_face=exit_face, exit_cs_name=EXIT_CS, exit_cs_x=cfg.geometry.exit_cs_x, exit_cs_y=cfg.geometry.exit_cs_y,
        scratch_dir=dirs.scratch, timeout_s=cfg.output.export_timeout_s,
        incoming_power_w=incoming_power_w(exc.ei_v_per_m, entrance.area_mm2),
    )
    face_geometry = describe_exit_face(hfss, ctx)
    lattice = exit_grid(face_geometry, cfg.exit_field) if cfg.exit_field.manual else None
    if lattice is not None:
        log.info("exit lattice: %d points per incident angle (%s)", lattice.lattice_points, face_geometry.bounds_method)
    if expected_lattice is not None:
        _require_expected_lattice(face_geometry, lattice, expected_lattice)
    if cfg.output.schema == 2:
        _require_v2_lattice(face_geometry.cross_section, lattice)
    # Checked (CDX-046): an AEDT that will not save stops the run before the licensed solve, not after it.
    save_project(hfss, "the setup")

    log.info("solving %s with %d cores (%d incident angles x 2 polarizations)", setup, cfg.solver.cores,
             len(phi_values) * len(theta_values))
    t_solve = time.perf_counter()
    stop.mark_stage("solve")
    solve(hfss, cfg.solver.cores)
    solve_s = time.perf_counter() - t_solve
    log.info("solve finished in %.1f s", solve_s)
    # A finished solve proves nothing (HPC step 4, baseline1: 66 s, no adaptive pass, no fields).
    # Ask AEDT what it solved, and keep its own messages: the solver's reason lives only there.
    messages = aedt_messages(hfss)
    for message in messages:
        # AEDT tags its entries [info], [warning], [error]; its errors are warnings here because the
        # runner decides below what is fatal.
        (log.warning if "[error]" in message or "[warning]" in message else log.info)("aedt: %s", message)
    variations = solved_variations(hfss, ctx.solution)
    log.info("solved variations of %s: %s", ctx.solution, variations)
    missing = missing_polarizations(variations, cfg.output.polarizations)
    if missing:
        raise RuntimeError(
            f"no solved variations for Ephi={missing} in {ctx.solution!r}: AEDT holds {variations}; "
            f"the solve ran for {solve_s:.1f} s without producing them. AEDT messages: " + " | ".join(messages)
        )
    # AEDT writes solution data into the project's results folder only when the project is saved; a run
    # that fails during extraction closes the project unsaved (HPC steps 4 and 4a lost their solves that way).
    # A save AEDT refuses (PyAEDT's False, or an exception) stops the run here, before any export, and before the
    # message that the solved project is kept (CDX-046).
    solved = SolvedContext(
        ctx=ctx, face_geometry=face_geometry, lattice=lattice, entrance=entrance, exit_face=exit_face, solid=solid,
        setup=setup, parametric=parametric, sphere=sphere, grid=grid, plane_wave=plane_wave, wall_facets=wall_facets,
        mesh_inherited=mesh_inherited, mesh_requested=mesh_requested, variations=variations, messages=messages,
        solve_s=solve_s, source=staged.source, source_sha=staged.source_sha, job_project=job_project,
        job_sha=staged.job_sha, recorded_id=staged.recorded_id, record=staged.record, run_design=run_design,
        versions=versions,
    )
    if record_solve is None:
        save_project(hfss, "the solve")
        return solved
    _save_and_record(hfss, solved, record_solve)
    stop.mark_stage(solve_record.CHECKPOINT_STAGE)
    try:
        solve_record.make_checkpoint(dirs.root, staged.job_project, on_sealed=lambda: stop.mark_stage("extraction"))
    except Exception as exc:  # noqa: BLE001 - any refusal keeps the solve and stops before extraction (OR-058)
        raise SolveNotRecorded(f"the checkpoint's barrier failed at {getattr(exc, 'step', 'an unnamed step')} "
                               f"({type(exc).__name__}: {exc})") from exc
    return solved


def _save_and_record(hfss: Any, solved: SolvedContext, record_solve: Callable[[SolvedContext], Callable[[str], None]]
                     ) -> None:
    """The solve's checked save and its record's publication under one signal hold (HF-059, OR-058). The record is
    built first, outside the hold (its launch scope read included); a build that fails still lets the save run, then
    stops the run with ``SolveNotRecorded``. A refused save (``SaveError``) publishes nothing. A stop that came during
    the hold is taken at the lift: after a failure the failure is raised, with the stop recorded and raised in the
    log, so the run still ends with the stop's code; after success the stop's ``SystemExit`` is raised, the record
    published. A failed publication is not retried: one that failed before its link left nothing (its temporary file
    is removed), one that failed after it (the directory's fsync) left a whole file whose publication did not complete,
    and either way the run stops before extraction with the solve kept."""
    from bbsim.hfss_setup import save_project

    build_error: Exception | None = None
    publish: Callable[[str], None] | None = None
    try:
        publish = record_solve(solved)
    except Exception as exc:  # noqa: BLE001 - the save still runs; the run then stops before extraction (OR-058)
        build_error = exc
    hold = licence_guard.hold_stop_signals()
    try:
        save_project(hfss, "the solve")
        saved_utc = _utc_now()
        if build_error is not None:
            raise SolveNotRecorded(f"the solve record could not be built ({type(build_error).__name__}: "
                                   f"{build_error})") from build_error
        try:
            publish(saved_utc)
        except Exception as exc:  # noqa: BLE001 - named; nothing was published unless the link was made (OR-058)
            raise SolveNotRecorded(f"the solve record's publication failed ({type(exc).__name__}: {exc})") from exc
    except BaseException:
        try:
            hold.lift()
        except BaseException as held:  # noqa: BLE001 - the stop is recorded and raised; the original goes up
            log.error("stop: %s(%s) taken as the signal hold was lifted after the solve's save or its record failed; "
                      "that failure is raised, and the run ends with the stop's code", type(held).__name__,
                      getattr(held, "code", held))
        raise
    hold.lift()


# BBRsim pairs the two polarizations' exit points by row and requires equal X, Y and Z to this (BBR012 at load).
POSITION_MATCH_M = 1e-12


def _require_shared_exit_points(waveguide0: Any, waveguide1: Any) -> None:
    """Row by row, the Ephi=0 and Ephi=1 tables must hold the same key and the same exit point to
    ``POSITION_MATCH_M`` in X, Y and Z; ``dataset_v2.build`` compares lattice nodes only. Names the first key."""
    keys0 = waveguide0[KEY_COLUMNS].to_numpy(dtype=float)
    keys1 = waveguide1[KEY_COLUMNS].to_numpy(dtype=float)
    if keys0.shape != keys1.shape or not np.array_equal(keys0, keys1):
        raise DatasetV2Error("the Ephi=0 and Ephi=1 waveguide tables do not list the same keys row by row: BBRsim "
                             "pairs the polarizations' exit points by row (BBR012)")
    xyz0 = waveguide0[["X", "Y", "Z"]].to_numpy(dtype=float)
    xyz1 = waveguide1[["X", "Y", "Z"]].to_numpy(dtype=float)
    diff = np.abs(xyz0 - xyz1)
    bad = ~(diff <= POSITION_MATCH_M)
    if bad.any():
        i = int(np.flatnonzero(bad.any(axis=1))[0])
        j = int(np.flatnonzero(bad[i])[0])
        phi, theta = keys0[i]
        row = i - int(np.flatnonzero(np.all(keys0 == keys0[i], axis=1))[0])
        raise DatasetV2Error(
            f"at (phi, theta) = ({phi:g}, {theta:g}) deg the Ephi=0 and Ephi=1 exit points differ in {'XYZ'[j]} by "
            f"{diff[i, j]!r} m at row {row} of the key (limit {POSITION_MATCH_M:g} m): BBRsim pairs them by row (BBR012)")


def _column_order_check(cfg: RunConfig, dirs: JobDirs, solved: SolvedContext,
                        extracted: Mapping[int, dataset_v2.Extracted], reference: Mapping | None, commit: str
                        ) -> tuple[dict, dict, dict | None]:
    """(block, reference, raw tables to keep as evidence or None). The reference job measures the reference on its
    own raw tables (HF-041); every other job validates the supplied one against its versions and exporter first."""
    aedt, pyaedt = solved.versions.get("aedt"), solved.versions.get("pyaedt")
    if reference is None:
        if not is_reference_job(cfg):
            raise DatasetV2Error(f"schema 2 needs the column-order reference for {cfg.project.dataset_id} at "
                                 f"{float(cfg.solver.frequency_ghz):g} GHz (--column-order-reference JSON; HF-041)")
        raw = {e: extracted[e].waveguide for e in (0, 1)}
        measured = dataset_v2.build_reference(raw, cfg.project.dataset_id, cfg.solver.frequency_ghz, str(dirs.root),
                                              commit, aedt, pyaedt, REPO_ROOT)
        return dataset_v2.order_check_block("reference", measured), measured, raw
    reference = dict(reference)
    dataset_v2.check_reference_compatible(reference, aedt, pyaedt, REPO_ROOT)
    return dataset_v2.order_check_block("shared_exporter", reference), reference, None


def _write_reference_evidence(scratch: Path, reference: Mapping, raw: Mapping[int, Any]) -> None:
    """The reference job keeps the two raw tables it hashed, byte for byte, and the reference object, so its
    ``raw_table_sha256`` can be checked against files on disk (HF-041)."""
    for e in (0, 1):
        path = scratch / f"column_order_reference_Ephi{e}.csv"
        path.write_bytes(raw[e].to_csv(index=False).encode())
        if sha256_file(path) != reference["raw_table_sha256"][str(e)]:
            raise RuntimeError(f"{path} does not hash to the reference's raw_table_sha256[{e!r}]")
    write_json(scratch / "column_order_reference.json", reference)


def extract_and_write(cfg: RunConfig, dirs: JobDirs, job_id: str, hfss: Any, solved: SolvedContext, t_start: float,
                      reference: dict | None = None, reexport: dict | None = None, *,
                      environment: EnvironmentState, session: OpenSession | None = None,
                      plan_record: Mapping | None = None, reuse: Mapping | None = None) -> Path:
    """Extract every polarization into memory, check, then write the CSVs, the manifest and the sidecar.

    Order (HF-052): both polarizations are extracted and checked for finite values; under
    schema 2 the column-order reference is measured (the reference job) or validated (every other job), the 2.0
    tables and sidecar blocks are built (``dataset_v2.build``); then the pairing and lattice checks. Only then is
    anything written, so a failure leaves no CSV, manifest or sidecar. Schema 1 writes the 1.0 tables and sidecar
    exactly as before. ``reexport`` (schema 2 only) is the --from-solved provenance for the sidecar; ``t_start`` is
    the job's start on ``time.perf_counter``. ``environment`` is the code checkout's state, which the caller read
    before the session: this runs after the licensed solve, so it never reads git itself. ``session``'s records go
    into the manifest, and its ``before_write`` runs after the last AEDT call (HF-057). ``plan_record`` (plan mode)
    is the manifest's ``plan`` block {path, sha256, index}; a single run records none. ``reuse`` (a re-extraction from
    a solve record, ``run_from_record``; OR-058) is the manifest's ``solver.solve_record`` block, with
    ``solver.reused_solution`` its ``source_job``; it goes into the manifest only, so the sidecar is built as a fresh
    run's, and it never comes with ``reexport``. Returns the manifest path.
    """
    from bbsim.convergence import qualify
    from bbsim.extract import RIM_BAND_REL, evaluate_exit_powers, extract_far_field, extract_waveguide
    from bbsim.hfss_setup import EXIT_CS, EXIT_FACE_LIST, export_convergence_text, save_project
    from bbsim.readers import require_finite_table

    stop.mark_stage("extraction")
    schema = cfg.output.schema
    if schema == 1 and reexport is not None:
        raise ValueError("a re-export record applies to schema 2 only; this run writes schema 1")
    if reexport is not None and reuse is not None:
        raise ValueError("a run reuses a solve either by --from-solved (reexport) or from its solve record (reuse), "
                         "never both")
    check_before_aedt(cfg, reference)   # pure; repeated here for callers that did not come through run_job
    if schema == 2:
        _require_v2_exit_face(cfg, solved)   # every path in, a --from-solved context included
    log.info("extraction started: Ephi=%s of %s from %s", ",".join(str(e) for e in cfg.output.polarizations),
             solved.run_design, solved.job_project)
    ctx = solved.ctx
    freq = cfg.solver.frequency_ghz
    dataset_id = cfg.project.dataset_id
    extracted: dict[int, dataset_v2.Extracted] = {}
    convergence: dict[str, str] = {}
    rim_log: dict[str, list] = {}

    with aedt_messages_on_error(hfss, set(solved.messages)):
        for ephi in cfg.output.polarizations:
            if schema == 2:
                abs_w, flux_w = evaluate_exit_powers(hfss, ctx, ephi)
                waveguide = extract_waveguide(hfss, ctx, ephi, solved.face_geometry, rim_log,
                                              exit_powers=(abs_w, flux_w))
            else:   # schema 1 evaluates |Re S| inside extract_waveguide and needs no flux
                abs_w, flux_w = {}, {}
                waveguide = extract_waveguide(hfss, ctx, ephi, solved.face_geometry, rim_log)
            far_field = extract_far_field(hfss, ctx, ephi)
            for name, table in (("waveguide.csv", waveguide), ("far_field.csv", far_field)):
                require_finite_table(table, f"{dataset_id} Ephi={ephi} {name}")
            extracted[ephi] = dataset_v2.Extracted(waveguide=waveguide, far_field=far_field, flux_w=flux_w, abs_w=abs_w)
            convergence[str(ephi)] = export_convergence_text(hfss, solved.setup, f"Ephi='{ephi}'",
                                                             dirs.logs / f"convergence_Ephi{ephi}.txt")
            log.info("extracted Ephi=%s (%d waveguide rows, %d far-field rows)", ephi, len(waveguide), len(far_field))
        save_project(hfss, "the extraction")      # checked (CDX-046): a refused save publishes nothing
    if session is not None:
        session.before_write()          # the run's AEDT calls are done: AEDT's temp directory goes back now (HF-057)

    # CDX-025: whether each polarization met the configured target. Recorded, not yet a gate (OR-027): the
    # job array's assembly will refuse unqualified datasets.
    qualification = {e: qualify(text, cfg.solver.max_delta_e) for e, text in convergence.items()}
    qualified = bool(qualification) and all(q["qualified"] for q in qualification.values())
    if not qualified:
        log.warning("convergence target %g not met or not shown (CDX-025; recorded in the manifest, not yet a "
                    "gate): %s", cfg.solver.max_delta_e,
                    "; ".join(f"Ephi={e}: {', '.join(q['reasons'])}" for e, q in qualification.items()
                              if not q["qualified"]))

    result = None
    evidence = None
    if schema == 2:
        order_check, reference, evidence = _column_order_check(cfg, dirs, solved, extracted, reference,
                                                               environment.commit)
        modes = modes_record_v2(solved.face_geometry.cross_section)
        if modes is None:
            raise DatasetV2Error(f"schema 2 has no modes for a {solved.face_geometry.cross_section['shape']!r} "
                                 "cross-section")
        result = dataset_v2.build(
            extracted, grid=solved.lattice, cross_section=solved.face_geometry.cross_section,
            incoming_w=ctx.incoming_power_w, phi_values=ctx.phi_values, theta_values=ctx.theta_values,
            ff_steps_deg=(solved.grid.theta_step_deg, solved.grid.phi_step_deg),
            polarization_filter_limit_ghz=modes["polarization_filter_limit_ghz"], order_check=order_check)
        _require_shared_exit_points(extracted[0].waveguide, extracted[1].waveguide)

    # Geant4 pairs the Ephi=0 and Ephi=1 exit points of each incident angle by row index.
    exit_point_counts = {e: ex.waveguide.groupby(KEY_COLUMNS).size().to_dict() for e, ex in extracted.items()}
    first_ephi, first_counts = next(iter(exit_point_counts.items()))
    for ephi, counts in exit_point_counts.items():
        if counts != first_counts:
            raise RuntimeError(
                f"exit-point counts per incident angle differ between polarization Ephi={first_ephi} and "
                f"Ephi={ephi}; Geant4 pairs them by row index. Ephi={first_ephi}: {first_counts}; Ephi={ephi}: {counts}"
            )
    retained = int(next(iter(first_counts.values())))
    lattice = solved.lattice
    lattice_points = lattice.lattice_points if lattice is not None else None
    if lattice_points is not None and retained > lattice_points:
        # HFSS can omit lattice points outside the solid but never add any: the lattice model is wrong,
        # and so would be the grid recorded in the manifest and the sidecar.
        raise RuntimeError(
            f"exit field has {retained} points per incident angle, more than the {lattice_points} points of "
            f"the ExportOnGrid lattice {lattice.counts}; the lattice model disagrees with the HFSS export"
        )
    outside_points = "omitted" if lattice_points is not None and retained < lattice_points else "none"

    # --- write phase: nothing above has written a CSV, manifest or sidecar --------------------------------------
    if evidence is not None:
        _write_reference_evidence(dirs.scratch, reference, evidence)
    outputs: dict[str, str] = {}
    files: dict[str, dict] = {}
    for ephi in cfg.output.polarizations:
        tables = ((result.waveguide[ephi], result.far_field[ephi]) if result is not None
                  else (extracted[ephi].waveguide, extracted[ephi].far_field))
        out_dir = dirs.dataset_dir(dataset_id, freq, ephi)
        out_dir.mkdir(parents=True, exist_ok=False)
        for name, table in zip(("waveguide.csv", "far_field.csv"), tables):
            path = out_dir / name
            table.to_csv(path, index=False)
            files[f"{out_dir.name}/{name}"] = {"sha256": sha256_file(path), "bytes": path.stat().st_size,
                                               "rows": len(table)}
        outputs[str(ephi)] = str(out_dir)
        log.info("wrote %s (%d waveguide rows, %d far-field rows)", out_dir, len(tables[0]), len(tables[1]))

    exc = cfg.excitation
    entrance, exit_face, face_geometry, grid = solved.entrance, solved.exit_face, solved.face_geometry, solved.grid
    exit_cs_z = [float(v) + 0.0 for v in np.cross(cfg.geometry.exit_cs_x, cfg.geometry.exit_cs_y)]
    solver = {"setup": solved.setup, "parametric_sweep": solved.parametric, "frequency_label": frequency_label(freq),
              "formulation": "TotalFields", "max_delta_e": cfg.solver.max_delta_e,
              "max_passes": cfg.solver.max_passes, "cores": cfg.solver.cores,
              "initial_mesh_settings": {"requested": solved.mesh_requested,
                                        "inherited_from_base_design": solved.mesh_inherited},
              "wall_facets": solved.wall_facets,
              "boundaries": {"rbin": "Radiation on entrance", "rbout": "Radiation on exit", "other faces": "default PEC"},
              "solved_variations": solved.variations, "convergence": convergence, "qualified": qualified,
              "convergence_qualification": {e: {k: q[k] for k in ("achieved", "target", "passes_completed",
                                                                  "max_passes", "converged", "qualified", "reasons")}
                                            for e, q in qualification.items()}}
    if reexport is not None:
        solver["reused_solution"] = reexport.get("source_job")
    if reuse is not None:   # the manifest only: the sidecar's builders never read it (OR-058)
        solver["reused_solution"] = reuse["source_job"]
        solver["solve_record"] = dict(reuse)
    exit_field = {"manual": cfg.exit_field.manual, "resolution_mm": list(cfg.exit_field.resolution_mm),
                  "step_mm": list(lattice.step_mm) if lattice is not None else None,
                  "points_in_si": True, "field_in_ref_cs": False, "coordinate_system": EXIT_CS,
                  "grid": lattice.axis_record() if lattice is not None else None, "lattice_points": lattice_points,
                  "retained_points_per_key": retained, "outside_points": outside_points,
                  "rim": {"rule": "every lattice point inside the disc kept; inside points without field set to zero; "
                                  "points outside dropped (ledger HF-029)",
                          "band_rel": RIM_BAND_REL, "per_key": rim_log} if rim_log else None}
    extra: dict[str, Any] = {}
    if result is not None:
        # Fresh pre-clamp powers (manifest-only provenance; reexport_check derives the dark flags from them), and the
        # diagnostics that are not sidecar fields.
        exit_field["raw_powers_per_key"] = result.raw_powers_per_key
        extra["transmittance_checks"] = {"flux_over_abs_re_s": result.flux_over_abs_re_s,
                                         "rho_per_key": result.rho_per_key}
    if plan_record is not None:
        extra["plan"] = {"path": str(plan_record["path"]), "sha256": plan_record["sha256"],
                         "index": plan_record["index"]}
    manifest = build_manifest(
        environment=environment,
        config=config_to_dict(cfg),
        job={"id": job_id, "root": str(dirs.root), "wall_time_s": time.perf_counter() - t_start,
             "solve_time_s": solved.solve_s},
        project=_project_block(cfg, solved),
        geometry={"object": cfg.geometry.object, "units": "mm", "material": solved.solid["material"],
                  "bounding_box_mm": solved.solid["bounding_box_mm"],
                  "entrance_face": asdict(entrance), "exit_face": asdict(exit_face),
                  "exit_cs": {"name": EXIT_CS, "x": list(cfg.geometry.exit_cs_x), "y": list(cfg.geometry.exit_cs_y),
                              "z": exit_cs_z},
                  "pose": cfg.geometry.pose, "symmetry": list(cfg.geometry.symmetry),
                  "cross_section": face_geometry.cross_section, "bounds_method": face_geometry.bounds_method,
                  "exit_face_vertex_count": face_geometry.vertex_count,
                  "edge_sampling_sagitta_mm": face_geometry.sagitta_mm},
        excitation={"plane_wave": solved.plane_wave, "ei_v_per_m": exc.ei_v_per_m,
                    "incident_phi_deg": ctx.phi_values.tolist(), "incident_theta_deg": ctx.theta_values.tolist(),
                    "polarizations": list(cfg.output.polarizations),
                    "polarization_convention": "Ephi=0: E_theta=1; Ephi=1: E_phi=1",
                    "incoming_power_w": ctx.incoming_power_w},
        solver=solver,
        far_field={"sphere": solved.sphere, "theta_step_deg": grid.theta_step_deg, "phi_step_deg": grid.phi_step_deg,
                   "points_per_angle": grid.points_per_angle, "coordinate_system": EXIT_CS,
                   "radiation_surface": EXIT_FACE_LIST,
                   "theta_deg": _axis_summary(grid.theta_values, grid.theta_step_deg),
                   "phi_deg": _axis_summary(grid.phi_values, grid.phi_step_deg)},
        exit_field=exit_field,
        outputs=outputs,
        versions=solved.versions,
        aedt=session.aedt if session is not None else None,
        aedt_temp=session.aedt_temp if session is not None else None,
        **extra,
    )
    manifest_path = dirs.root / "manifest.json"
    write_json(manifest_path, manifest)
    for out_dir in outputs.values():
        shutil.copy2(manifest_path, Path(out_dir) / "manifest.json")
    # Built from the manifest exactly as written, so the sidecar cannot disagree with it. Never edited afterwards:
    # the record shares objects with the parsed manifest.
    written, manifest_sha = json.loads(manifest_path.read_text()), sha256_file(manifest_path)
    if result is None:
        record = build_dataset_record(written, manifest_sha, files)
    else:
        record = build_dataset_record_v2(written, manifest_sha, files, result.blocks, reexport)
    write_json(dirs.root / dataset_record_name(dataset_id, freq), record)
    log.info("wrote the schema-%d sidecar %s", schema, dataset_record_name(dataset_id, freq))
    return manifest_path


# --- --from-solved: a fresh schema-2 extraction on a copy of a solved job, no solve (HF-050) ------------------------

@dataclass(frozen=True)
class SourceJob:
    """A finished job to re-export: its directory, its manifest exactly as read (never modified), the run
    configuration built from that manifest's ``config`` block with ``output.schema`` set to 2, its solved project
    and ``.aedtresults`` folder, and the manifest's sha256."""

    job_dir: Path
    manifest: dict
    config: RunConfig
    project: Path
    results: Path
    manifest_sha256: str


def _manifest_field(manifest: Mapping, section: str, key: str) -> Any:
    block = manifest.get(section)
    if not isinstance(block, Mapping) or key not in block:
        raise ValueError(f"the source manifest has no {section}.{key}")
    return block[key]


def _check_source_records(cfg: RunConfig, manifest: Mapping) -> None:
    """The re-export asks AEDT for the source's run design, solution, far-field sphere and incidence keys by the names
    and grids this code derives from the source's config; refuse a source that recorded different ones, before any
    copy, rather than halfway through the extraction."""
    from bbsim.hfss_setup import far_field_sphere
    from bbsim.naming import setup_name

    freq = cfg.solver.frequency_ghz
    exc = cfg.excitation
    sphere, grid = far_field_sphere(cfg.far_field, freq)
    derived = {
        ("project", "run_design"): frequency_design_name(cfg.project.design, freq),
        ("solver", "setup"): setup_name(freq),
        ("far_field", "sphere"): sphere,
        ("far_field", "theta_step_deg"): grid.theta_step_deg,
        ("far_field", "phi_step_deg"): grid.phi_step_deg,
        ("far_field", "points_per_angle"): grid.points_per_angle,
        ("excitation", "incident_phi_deg"): incident_angle_values(exc.phi_lower_deg, exc.phi_upper_deg,
                                                                  exc.phi_step_deg).tolist(),
        ("excitation", "incident_theta_deg"): incident_angle_values(exc.theta_lower_deg, exc.theta_upper_deg,
                                                                    exc.theta_step_deg).tolist(),
    }

    def same(recorded: Any, value: Any) -> bool:
        if isinstance(value, str) or isinstance(recorded, str):
            return recorded == value
        try:
            return bool(np.shape(recorded) == np.shape(value) and np.allclose(recorded, value, rtol=1e-12, atol=1e-9))
        except (TypeError, ValueError):
            return False

    differ = [f"{section}.{key}: recorded {_manifest_field(manifest, section, key)!r}, derived {value!r}"
              for (section, key), value in derived.items() if not same(_manifest_field(manifest, section, key), value)]
    if differ:
        raise ValueError("the source job's manifest records what this code would not reproduce from its config: "
                         + "; ".join(differ))


def load_source_job(job_dir: Path) -> SourceJob:
    """Read and check a finished job for --from-solved, without changing it: its ``manifest.json``, its solved
    project (``project/<name>.aedt``, the manifest's ``job_copy``) and that project's ``.aedtresults`` folder must
    exist. The configuration is a deep copy of the manifest's ``config`` block with
    ``output.schema`` = 2, whether the source recorded 1 or nothing (HF-050); every other setting is the source's.
    The job must sit in its dataset folder, where the fresh job goes."""
    job_dir = Path(os.path.abspath(job_dir))
    manifest_path = job_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"no manifest.json in {job_dir}: --from-solved needs a finished job")
    manifest = json.loads(manifest_path.read_text())
    if not isinstance(manifest, dict):
        raise ValueError(f"{manifest_path} must hold a manifest object, got {type(manifest).__name__}")
    project = job_dir / "project" / Path(_manifest_field(manifest, "project", "job_copy")).name
    if not project.is_file():
        raise FileNotFoundError(f"the source job's solved project {project} does not exist")
    results = project.with_suffix(".aedtresults")
    if not results.is_dir():
        raise FileNotFoundError(f"the source job's solution folder {results} (.aedtresults) does not exist")
    _manifest_field(manifest, "project", "run_design")
    raw = manifest.get("config")
    if not isinstance(raw, Mapping):
        raise ValueError(f"{manifest_path} has no config block")
    raw = copy.deepcopy(dict(raw))
    output = raw.get("output")
    raw["output"] = {**(output if isinstance(output, Mapping) else {}), "schema": 2}
    # A re-export is judged against its source, whatever the source recorded (a source made before CDX-039 records
    # nothing); the fresh manifest records it, equal to the sidecar's provenance.reexport.source_job.
    raw["acceptance"] = {"kind": "reexport_check", "reference_job": str(job_dir)}
    cfg = build_config(raw)
    if cfg.solver.frequency_ghz is None:
        # A config may leave it to a plan (HF-057, OR-047), but a finished job always ran at one and records it.
        raise ValueError(f"{manifest_path}'s config records no solver.frequency_ghz: a finished job records its own")
    folder = f"{cfg.project.dataset_id}_{frequency_label(cfg.solver.frequency_ghz)}"
    if job_dir.parent.name != folder:
        raise ValueError(f"the source job {job_dir} is not in its dataset folder {folder}/, where the fresh job goes")
    record = manifest["project"].get("dataset_id_record") or {}
    if record.get("dataset_id") is not None and record["dataset_id"] != cfg.project.dataset_id:
        raise ValueError(f"the source manifest's config dataset_id {cfg.project.dataset_id!r} disagrees with its "
                         f"dataset_id record {record!r}")
    _check_source_records(cfg, manifest)
    return SourceJob(job_dir=job_dir, manifest=manifest, config=cfg, project=project, results=results,
                     manifest_sha256=sha256_file(manifest_path))


def reexport_job_dirs(source: SourceJob, job_id: str) -> JobDirs:
    """The fresh job's directories, in the source's dataset folder (``<dataset>_<label>/job_<job_id>``); an existing
    job directory, the source's own included, is refused."""
    return create_job_dirs(source.job_dir.parent.parent, source.config.project.dataset_id,
                           source.config.solver.frequency_ghz, job_id)


def check_before_copy(source: SourceJob, reference: Mapping | None) -> None:
    """--from-solved: refuse, before the source's project and ``.aedtresults`` (about 2.5 GB) are copied or AEDT
    starts, what the configuration and this checkout can refuse: ``check_before_aedt``; a source whose manifest
    records a gap material that is not vacuum (CDX-029); and a supplied column-order reference measured with other
    exporter files or another PyAEDT (HF-041). The AEDT-side checks after the copy is opened stay the authority:
    the AEDT version and the solid's material as AEDT reports it."""
    check_before_aedt(source.config, reference)
    geometry = source.manifest.get("geometry")
    if isinstance(geometry, Mapping) and "material" in geometry and not is_vacuum(geometry["material"]):
        raise ValueError(f"the source job's manifest records gap {vacuum_refusal(geometry['material'])}")
    if reference is not None:
        _check_reference_before_aedt(reference)


def _check_reference_before_aedt(reference: Mapping) -> None:
    """A supplied column-order reference against this checkout's exporter files and the installed PyAEDT, before any
    copy or AEDT session (HF-041)."""
    from bbsim.session import pyaedt_version

    try:
        installed = pyaedt_version()
    except ImportError as exc:
        raise DatasetV2Error(f"PyAEDT cannot be imported ({exc}), so the column-order reference cannot be "
                             "checked against it") from exc
    dataset_v2.check_reference_before_aedt(dict(reference), installed, REPO_ROOT)


def stage_solved_job(source: SourceJob, dirs: JobDirs) -> StagedProject:
    """Copy the source's solved project and its ``.aedtresults`` into the fresh job, before any AEDT session, as
    step 8b's ``diagnose_poynting.py`` (archived in bbridge) copied a solved job; AEDT opens only the copy, so the
    source is never written."""
    job_project = dirs.project / source.project.name
    shutil.copy2(source.project, job_project)
    shutil.copytree(source.results, dirs.project / source.results.name)
    source_sha, job_sha = sha256_file(source.project), sha256_file(job_project)
    if job_sha != source_sha:
        raise RuntimeError(f"the copy {job_project} does not hash to its source {source.project}")
    record = source.manifest["project"].get("dataset_id_record") or {}
    return StagedProject(source=source.project, source_sha=source_sha, job_project=job_project, job_sha=job_sha,
                         recorded_id=record.get("dataset_id"),
                         record=Path(record["path"]) if record.get("path") else None)


def prepare_from_solved(source: SourceJob, dirs: JobDirs, job_id: str, hfss: Any, staged: StagedProject
                        ) -> SolvedContext:
    """Open the solved run design in the job's copy and rebuild the extraction context from its geometry, as
    ``prepare_and_solve`` builds it, without setting up or solving anything. Both polarizations must be solved
    already. ``staged`` is ``stage_solved_job``'s copy, which ``hfss`` opened. ``solve_s`` is None; the solve's mesh
    and facet settings are the source manifest's."""
    from bbsim.extract import ExtractionContext, describe_exit_face, exit_grid
    from bbsim.geometry import select_faces
    from bbsim.hfss_setup import (
        EXIT_CS,
        add_exit_flux_expression,
        add_outgoing_power_expression,
        aedt_messages,
        far_field_sphere,
        missing_polarizations,
        set_total_fields,
        solved_variations,
    )
    from bbsim.inventory import object_record
    from bbsim.naming import parametric_setup_name, plane_wave_name, setup_name
    from bbsim.session import aedt_versions

    stop.mark_stage("setup")
    cfg = source.config
    freq = cfg.solver.frequency_ghz
    run_design = source.manifest["project"]["run_design"]
    exc = cfg.excitation
    phi_values = incident_angle_values(exc.phi_lower_deg, exc.phi_upper_deg, exc.phi_step_deg)
    theta_values = incident_angle_values(exc.theta_lower_deg, exc.theta_upper_deg, exc.theta_step_deg)

    versions = aedt_versions(hfss)
    log.info("versions: %s", versions)
    if run_design not in hfss.design_list:
        raise RuntimeError(f"design {run_design!r} not in {staged.job_project}; designs: {list(hfss.design_list)}")
    if hfss.design_name != run_design:
        hfss.set_active_design(run_design)
    if hfss.modeler.model_units != "mm":
        raise RuntimeError(f"model units are {hfss.modeler.model_units!r}; the configuration assumes mm")
    solution = last_adaptive_solution(freq)
    variations = solved_variations(hfss, solution)
    log.info("solved variations of %s: %s", solution, variations)
    missing = missing_polarizations(variations, cfg.output.polarizations)
    if missing:
        raise RuntimeError(f"no solved variations for Ephi={missing} in {solution!r} of {staged.job_project} (copied "
                           f"from {source.job_dir}): AEDT holds {variations}, and a re-export never solves")

    entrance, exit_face = select_faces(hfss, cfg.geometry)
    _require_v2_exit_normal(cfg, exit_face)
    solid = object_record(hfss, cfg.geometry.object)
    _require_vacuum(solid)
    log.info("entrance face %s, exit face %s, material %s", entrance, exit_face, solid["material"])
    # The field type is a post-processing setting: HPC step 8b set it on copies of these solved projects and then
    # evaluated their fields. The source run set the same before its solve.
    set_total_fields(hfss)
    # HF-052: both named expressions are re-defined exactly as a fresh run defines them, the clear in
    # add_outgoing_power_expression first, not exit_flux alone: every
    # solve since the schema-2 runner (b2af196) saves exit_flux in its run design, and what AEDT does when a name
    # is added twice is unverified. Named expressions are calculator definitions; they do not touch the solution.
    add_outgoing_power_expression(hfss)
    add_exit_flux_expression(hfss)
    sphere, grid = far_field_sphere(cfg.far_field, freq)   # the solved design holds this sphere (load_source_job)

    ctx = ExtractionContext(
        frequency_ghz=freq, solution=solution, sphere_name=sphere,
        phi_values=phi_values, theta_values=theta_values, grid=grid, exit_field=cfg.exit_field,
        exit_face=exit_face, exit_cs_name=EXIT_CS, exit_cs_x=cfg.geometry.exit_cs_x, exit_cs_y=cfg.geometry.exit_cs_y,
        scratch_dir=dirs.scratch, timeout_s=cfg.output.export_timeout_s,
        incoming_power_w=incoming_power_w(exc.ei_v_per_m, entrance.area_mm2),
    )
    face_geometry = describe_exit_face(hfss, ctx)
    lattice = exit_grid(face_geometry, cfg.exit_field) if cfg.exit_field.manual else None
    _require_v2_lattice(face_geometry.cross_section, lattice)
    log.info("exit lattice: %d points per incident angle (%s)", lattice.lattice_points, face_geometry.bounds_method)
    solver = source.manifest.get("solver") or {}
    mesh = solver.get("initial_mesh_settings") or {}
    return SolvedContext(
        ctx=ctx, face_geometry=face_geometry, lattice=lattice, entrance=entrance, exit_face=exit_face, solid=solid,
        setup=setup_name(freq), parametric=parametric_setup_name(freq), sphere=sphere, grid=grid,
        plane_wave=plane_wave_name(freq), wall_facets=solver.get("wall_facets"),
        mesh_inherited=mesh.get("inherited_from_base_design"), mesh_requested=mesh.get("requested"),
        variations=variations, messages=aedt_messages(hfss), solve_s=None, source=staged.source,
        source_sha=staged.source_sha, job_project=staged.job_project, job_sha=staged.job_sha,
        recorded_id=staged.recorded_id, record=staged.record, run_design=run_design, versions=versions,
    )


def run_from_solved(source: SourceJob, dirs: JobDirs, job_id: str, reference: dict | None = None, *,
                    aedt_temp: tempdir.TempSettings | None = None, launch_timeout_s: float = DEFAULT_LAUNCH_TIMEOUT_S,
                    environment: EnvironmentState | None = None) -> Path:
    """--from-solved: copy the source's solved project and results, open the copy, extract and write schema 2 with
    no solve. The convergence tables are exported fresh from the opened design and qualified against the source's
    target (CDX-025); the sidecar records ``provenance.reexport`` and the manifest ``solver.reused_solution``.
    ``aedt_temp``, ``launch_timeout_s`` and ``environment`` as for ``run_job`` (HF-057)."""
    from bbsim.session import aedt_versions

    t_start = time.perf_counter()
    cfg = source.config
    check_before_copy(source, reference)
    environment = environment_state(REPO_ROOT) if environment is None else environment
    temp = tempdir.TempSettings() if aedt_temp is None else aedt_temp
    staged = stage_solved_job(source, dirs)
    reexport = {"source_job": str(source.job_dir), "source_manifest_sha256": source.manifest_sha256,
                "tool": REEXPORT_TOOL, "git_commit": environment.commit}
    with open_session(staged.job_project, source.manifest["project"]["run_design"], cfg.project.aedt_version, dirs,
                      temp, launch_timeout_s, cores=None) as session:     # no solve here (HF-060)
        _check_versions_for_reference(reference, aedt_versions(session.hfss))
        solved = prepare_from_solved(source, dirs, job_id, session.hfss, staged)
        return extract_and_write(cfg, dirs, job_id, session.hfss, solved, t_start, reference, reexport,
                                 environment=environment, session=session)


# --- a re-extraction from a solve record: the core both routes share, no solve (OR-058, HF-059) ---------------------
#
# A route reads the source's receipt and seal once (``solve_record.read_source_evidence``), runs its own checks (the
# source lease among them) before its job exists, and hands the evidence to ``run_from_record``. This path reads the
# source's evidence and its ``checkpoint/`` only: never ``<source job>/project/``, and it writes nothing in the source.

class RecordRefused(ValueError):
    """A re-extraction from a solve record refused (OR-058). ``stage`` says where the refusal came from, never where a
    stop landed (``stopped.json``'s stage says that): ``before copy`` (the record, the configuration, the new job's
    place or this installation cannot re-extract it; nothing written), ``copy`` (the checkpoint or its private copy is
    not what the seal binds), ``launch`` (the session's versions are not the record's) or ``setup`` (the session opened
    another project, or the reopened project is not what the record binds). ``reason`` is the refusal's text. Nothing
    is solved, and the source is never written. A launch failure or an extraction error is never one of these."""

    def __init__(self, stage: str, reason: str):
        super().__init__(f"re-extraction refused in stage {stage}: {reason}")
        self.stage = stage
        self.reason = reason


@dataclass(frozen=True)
class StagedRecord:
    """A solve record's checkpoint staged into a new job (OR-058). ``staged`` is the solve's staging as the record
    gives it, with ``job_project`` the new job's private copy; ``results`` is the copy's ``.aedtresults`` and
    ``results_id`` its device and inode as verified; ``receipt_copy`` and ``seal_copy`` are the evidence copies in the
    job; ``inventory_sha256`` and ``aedt_sha256`` are the seal's, found true of the copy."""

    staged: StagedProject
    results: Path
    results_id: tuple[int, int]
    receipt_copy: Path
    seal_copy: Path
    inventory_sha256: str
    aedt_sha256: str

    @property
    def job_project(self) -> Path:
        """The new job's private copy of the ``.aedt``, which AEDT opens."""
        return self.staged.job_project


# The record's fields the core reads: an absent one refuses before the copy.
_RECORD_FIELDS = (("config",), ("git_commit",), ("environment_state",), ("versions",), ("host",), ("slurm",),
                  ("aedt",), ("lease",), ("job", "root"), ("job", "solve_time_s"), ("solve", "saved_utc"),
                  ("project", "source_path"), ("project", "source_sha256"), ("project", "job_copy"),
                  ("project", "job_copy_sha256_before_run"), ("project", "dataset_id_record"),
                  ("project", "base_design"), ("project", "run_design"), ("geometry", "material"),
                  ("excitation", "plane_wave"), ("solver", "setup"), ("solver", "parametric_sweep"),
                  ("solver", "solution"), ("solver", "wall_facets"),
                  ("solver", "initial_mesh_settings", "requested"),
                  ("solver", "initial_mesh_settings", "inherited_from_base_design"),
                  ("solver", "solved_variations"), ("far_field", "sphere"), ("far_field", "theta_step_deg"),
                  ("far_field", "phi_step_deg"), ("far_field", "points_per_angle"),
                  ("excitation", "incident_phi_deg"), ("excitation", "incident_theta_deg"), ("exit_field",))

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_VARIATION = re.compile(rf"\s*{_NAME}='[^']*'(?:\s+{_NAME}='[^']*')*\s*")
_ASSIGNMENT = re.compile(rf"({_NAME})='([^']*)'")


def _record_value(receipt: Mapping[str, Any], *keys: str) -> Any:
    """``receipt[k1][k2]...``, or a refusal before the copy naming the absent field."""
    value: Any = receipt
    for key in keys:
        if not isinstance(value, Mapping) or key not in value:
            raise RecordRefused("before copy", f"the solve record has no {'.'.join(keys)}")
        value = value[key]
    return value


def _canonical_value(value: str) -> str:
    try:
        number = float(value)
    except ValueError:
        return value
    return repr(number) if math.isfinite(number) else value


def canonical_variation(text: Any) -> tuple[tuple[str, str], ...] | None:
    """A solved variation's assignments sorted by name, a numeric value as its number, so ``Ephi='1'``,
    `` Ephi='1' `` and ``Ephi='1.0'`` are one variation (OR-058). None for anything else: not a string, empty, not
    space-separated ``name='value'`` pairs, or a name given twice."""
    if not isinstance(text, str) or not _VARIATION.fullmatch(text):
        return None
    pairs = _ASSIGNMENT.findall(text)
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        return None
    return tuple(sorted((name, _canonical_value(value)) for name, value in pairs))


def _canonical_variations(values: Any, whose: str, problems: list[str]) -> dict[tuple, list[str]]:
    """{canonical variation: the strings of ``values`` that give it}; malformed and repeated ones are added to
    ``problems``, named as given."""
    found: dict[tuple, list[str]] = {}
    if not isinstance(values, (list, tuple)):
        problems.append(f"{whose} solved variations {values!r} are not a list")
        return found
    for text in values:
        canonical = canonical_variation(text)
        if canonical is None:
            problems.append(f"{whose} variation {text!r} is malformed")
        else:
            found.setdefault(canonical, []).append(text)
    problems += [f"{whose} variation {texts[0]!r} is a duplicate (given as {texts})" for texts in found.values()
                 if len(texts) > 1]
    return found


def variation_problems(observed: Any, recorded: Any) -> list[str]:
    """How AEDT's solved variations ``observed`` differ from the record's ``recorded``, compared as canonical
    assignments in any order: malformed, duplicate, missing or extra ones (OR-058). Empty when they agree."""
    problems: list[str] = []
    want = _canonical_variations(recorded, "the record's", problems)
    got = _canonical_variations(observed, "AEDT's", problems)
    problems += [f"the record's variation {texts[0]!r} is missing from AEDT's" for c, texts in want.items()
                 if c not in got]
    problems += [f"AEDT's variation {texts[0]!r} is extra: the record has none such" for c, texts in got.items()
                 if c not in want]
    return problems


def _same_release(recorded: Any, release: Any) -> bool:
    """The record's AEDT version is of the configured release: equal to it, or the release with one numeric part
    more (``2025.2.0`` for ``2025.2``, as AEDT's GetVersion gives it)."""
    if not isinstance(recorded, str) or not isinstance(release, str) or not release:
        return False
    head, _, last = recorded.rpartition(".")
    return recorded == release or (head == release and last.isdigit())


def _recorded_dataset(receipt: Mapping[str, Any]) -> tuple[str | None, Path | None]:
    """The record's ``project.dataset_id_record`` as (dataset id, record path)."""
    record = _record_value(receipt, "project", "dataset_id_record")
    if not isinstance(record, Mapping) or "dataset_id" not in record or "path" not in record:
        raise RecordRefused("before copy", f"the solve record's project.dataset_id_record {record!r} is not "
                                           "{path, dataset_id}")
    path = record["path"]
    if path is not None and not isinstance(path, str):
        raise RecordRefused("before copy", f"the solve record's project.dataset_id_record.path {path!r} is not a "
                                           "path")
    return record["dataset_id"], Path(path) if path else None


def _differing_fields(ours: Any, recorded: Any, prefix: str = "") -> list[str]:
    """The dotted fields where the run's config ``ours`` (as ``config_to_dict`` gives it) and the record's
    ``recorded`` differ, compared as JSON, each with both values (OR-058)."""
    if isinstance(ours, Mapping) and isinstance(recorded, Mapping):
        found: list[str] = []
        for key in sorted(set(ours) | set(recorded), key=str):
            name = f"{prefix}.{key}" if prefix else str(key)
            if key not in recorded:
                found.append(f"{name}: not recorded, this run's {ours[key]!r}")
            elif key not in ours:
                found.append(f"{name}: recorded {recorded[key]!r}, not in this run's")
            else:
                found += _differing_fields(ours[key], recorded[key], name)
        return found
    if json.dumps(ours, sort_keys=True) == json.dumps(recorded, sort_keys=True):
        return []
    return [f"{prefix or 'config'}: recorded {recorded!r}, this run's {ours!r}"]


def _job_at_or_beneath(new_root: str | os.PathLike, source_root: str | os.PathLike) -> bool:
    """Whether ``new_root`` is ``source_root`` or lies beneath it, by path components, both resolved for this comparison
    only (``/home`` is ``/resnick/home`` on the cluster): a sibling whose name extends the source's is not beneath it.
    What is recorded stays as spelled."""
    new, source = os.path.realpath(new_root), os.path.realpath(source_root)
    return os.path.commonpath([new, source]) == source


def _check_new_job_outside_source(new_root: str | os.PathLike, source_root: str | os.PathLike) -> None:
    """Refuse, in stage ``before copy`` and before anything is written, a new job at or beneath its source job: a
    re-extraction writes only into a new job, and never in its source (OR-058)."""
    if _job_at_or_beneath(new_root, source_root):
        raise RecordRefused("before copy", f"the new job {new_root} is at or beneath its source job {source_root}: a "
                                           "re-extraction writes only into a new job beside its source")


def check_record_before_copy(evidence: solve_record.SourceEvidence, cfg: RunConfig, reference: Mapping | None
                             ) -> None:
    """What a re-extraction refuses before anything is copied or AEDT starts (OR-058). Each refusal is a
    ``RecordRefused`` in stage ``before copy``. Reads nothing but the evidence already read, and writes nothing.

    Refused, in order:
    - a seal that does not bind the receipt read;
    - what ``check_before_aedt`` refuses;
    - a record without a field the core reads, or with a ``job.solve_time_s`` that is not a number of seconds, or a
      ``project.source_path`` that is not a string;
    - a run whose config is not the record's: ``config_to_dict(cfg)`` against the record's ``config``, compared as JSON,
      the reason naming each field that differs (the core qualifies, scales and selects by ``cfg``);
    - a record whose run design, setup, sphere or incidence grids are not those ``cfg`` derives
      (``_check_source_records``), or whose solution, base design or dataset differ, or whose
      ``project.dataset_id_record.path`` is not a string (a null one stays valid);
    - a gap that is not vacuum;
    - recorded solved variations that are malformed, repeated or lack a polarization of the run;
    - a seal whose project is not the record's ``project.job_copy`` by name;
    - an installed PyAEDT that is not the record's;
    - a configured AEDT release that is not the release of the record's AEDT.

    The last two are known without a session, so they are checked under either schema, with or without a reference.
    The routes check the rest before this: the source lease, the reference's identity with the solve's, and the
    checkout."""
    from bbsim.hfss_setup import missing_polarizations
    from bbsim.session import pyaedt_version

    receipt, seal = evidence.receipt, evidence.seal
    if seal.get("receipt", {}).get("sha256") != evidence.receipt_sha256:
        raise RecordRefused("before copy",
                            f"the seal does not bind the receipt read (sha256 {evidence.receipt_sha256})")
    try:
        check_before_aedt(cfg, reference)
    except ValueError as exc:
        raise RecordRefused("before copy", str(exc)) from exc
    for keys in _RECORD_FIELDS:
        _record_value(receipt, *keys)
    solve_s = receipt["job"]["solve_time_s"]
    if isinstance(solve_s, bool) or not isinstance(solve_s, (int, float)) or not math.isfinite(solve_s) \
            or solve_s < 0:
        raise RecordRefused("before copy", f"the solve record's job.solve_time_s {solve_s!r} is not a number of "
                                           "seconds")
    source_path = receipt["project"]["source_path"]
    if not isinstance(source_path, str) or not source_path:
        raise RecordRefused("before copy", f"the solve record's project.source_path {source_path!r} is not a path")
    recorded_config, ours = receipt["config"], config_to_dict(cfg)
    try:
        same = json.dumps(ours, sort_keys=True) == json.dumps(recorded_config, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise RecordRefused("before copy", f"the run's config cannot be compared with the record's as JSON: "
                                           f"{exc}") from exc
    if not same:
        raise RecordRefused("before copy", "the run's config is not the solve record's: "
                                           + _listing(_differing_fields(ours, recorded_config)))
    try:
        _check_source_records(cfg, receipt)
    except ValueError as exc:
        raise RecordRefused("before copy", f"the solve record does not fit this configuration: {exc}") from exc
    recorded_id, _ = _recorded_dataset(receipt)
    derived = {("solver", "solution"): last_adaptive_solution(cfg.solver.frequency_ghz),
               ("project", "base_design"): cfg.project.design}
    differ = [f"{'.'.join(keys)}: recorded {receipt[keys[0]][keys[1]]!r}, derived {value!r}"
              for keys, value in derived.items() if receipt[keys[0]][keys[1]] != value]
    if recorded_id is not None and recorded_id != cfg.project.dataset_id:
        differ.append(f"project.dataset_id_record gives {recorded_id!r}, the config {cfg.project.dataset_id!r}")
    if differ:
        raise RecordRefused("before copy", "the solve record names what this configuration would not reproduce: "
                                           + "; ".join(differ))
    material = receipt["geometry"]["material"]
    if not isinstance(material, str) or not is_vacuum(material):
        raise RecordRefused("before copy", f"the solve record's gap {vacuum_refusal(material)}")
    problems: list[str] = []
    recorded = receipt["solver"]["solved_variations"]
    _canonical_variations(recorded, "the record's", problems)
    if not problems:
        missing = missing_polarizations(recorded, cfg.output.polarizations)
        if missing:
            problems.append(f"the record's solved variations {recorded} lack Ephi={missing}")
    if problems:
        raise RecordRefused("before copy", "; ".join(problems))
    job_copy = receipt["project"]["job_copy"]
    if not isinstance(job_copy, str) or Path(job_copy).name != seal["project"]["aedt"]:
        raise RecordRefused("before copy", f"the seal's project {seal['project']['aedt']!r} is not the record's "
                                           f"project.job_copy {job_copy!r} by name")
    versions = receipt["versions"]
    if not (isinstance(versions, Mapping) and isinstance(versions.get("pyaedt"), str)
            and isinstance(versions.get("aedt"), str)):
        raise RecordRefused("before copy", f"the solve record's versions {versions!r} do not name AEDT and PyAEDT")
    try:
        installed = pyaedt_version()
    except ImportError as exc:
        raise RecordRefused("before copy", f"PyAEDT cannot be imported ({exc}), so it cannot be checked against the "
                                           f"record's {versions['pyaedt']!r}") from exc
    if installed != versions["pyaedt"]:
        raise RecordRefused("before copy", f"the installed PyAEDT {installed!r} is not the record's "
                                           f"{versions['pyaedt']!r}")
    if not _same_release(versions["aedt"], cfg.project.aedt_version):
        raise RecordRefused("before copy", f"the configured AEDT release {cfg.project.aedt_version!r} is not the "
                                           f"release of the record's AEDT {versions['aedt']!r}")


def _listing(items: Sequence[str], limit: int = 8) -> str:
    more = len(items) - limit
    return "; ".join(items[:limit]) + (f"; and {more} more" if more > 0 else "")


def stage_from_record(evidence: solve_record.SourceEvidence, dirs: JobDirs) -> StagedRecord:
    """Stage the record's sealed checkpoint into the new job, in stage ``copy`` and before any AEDT session, so a stop
    here holds no lease (OR-058, HF-059).

    The receipt and seal bytes the route read are published first, unchanged and exclusively, as
    ``source_solve_record.json`` and ``source_solve_checkpoint.json``. The source's ``checkpoint/`` is then checked
    against the seal by structure alone (``verify_tree`` without reading a byte) and walked, and its ``.aedt`` and
    ``.aedtresults`` are copied into the job's empty ``project/`` under the sealed names, each checkpoint file read
    once and hashed as it is copied (``copy_tree``): the copied digests must be the seal's, file for file, both ways.
    Then the private copy is read back against the seal (``verify_tree``), and no copied file may share a device and
    inode with the checkpoint.

    Any failure, an ``OSError`` included, is ``RecordRefused`` in stage ``copy``. Nothing written is removed: the
    job's evidence copies exist and its ``project/`` is no longer empty, so the job is never resumed into a complete
    copy, and a retry is a new job from the original record. Reads ``<source job>/checkpoint/`` only; writes nothing
    in the source."""
    stop.mark_stage("copy")
    seal, receipt = evidence.seal, evidence.receipt
    aedt, results = seal["project"]["aedt"], seal["project"]["results"]
    recorded_id, record = _recorded_dataset(receipt)
    staged = StagedProject(source=Path(receipt["project"]["source_path"]),
                           source_sha=receipt["project"]["source_sha256"], job_project=dirs.project / aedt,
                           job_sha=receipt["project"]["job_copy_sha256_before_run"], recorded_id=recorded_id,
                           record=record)
    checkpoint = Path(evidence.job_root) / solve_record.CHECKPOINT_DIR
    receipt_copy, seal_copy = dirs.root / solve_record.RECEIPT_COPY_NAME, dirs.root / solve_record.SEAL_COPY_NAME
    try:
        if os.listdir(dirs.project):
            raise RecordRefused("copy", f"{dirs.project} is not empty: a checkpoint is staged only into a new job")
        for path, data, digest in ((receipt_copy, evidence.receipt_bytes, evidence.receipt_sha256),
                                   (seal_copy, evidence.seal_bytes, evidence.seal_sha256)):
            if solve_record.publish_bytes(path, data) != digest:
                raise RecordRefused("copy", f"{path} does not hash to the bytes read from the source")
        solve_record.verify_tree(checkpoint, seal, hashes=False)
        inventory, problems = solve_record.walk(checkpoint)
        if problems:
            raise RecordRefused("copy", f"{checkpoint}: {_listing(problems)}")
        log.info("staging %s (%d files, %d bytes, sealed in %s) into %s", checkpoint, seal["totals"]["files"],
                 seal["totals"]["bytes"], solve_record.SEAL_NAME, dirs.project)
        copied = solve_record.copy_tree(checkpoint, dirs.project, inventory)
        sealed = {f["path"]: (f["size"], f["sha256"]) for f in seal["files"]}
        differ = [f"{rel}: copied {copied.get(rel)}, sealed {sealed.get(rel)}"
                  for rel in sorted(set(sealed) | set(copied)) if copied.get(rel) != sealed.get(rel)]
        if differ:
            raise RecordRefused("copy", f"{checkpoint} does not match its seal as it was copied: {_listing(differ)}")
        tree = solve_record.verify_tree(dirs.project, seal)
        found, problems = solve_record.walk(dirs.project)
        sources = {(e.dev, e.ino) for e in inventory.values() if e.kind == "file"}
        problems += [f"{rel} shares its device and inode with the checkpoint" for rel, e in sorted(found.items())
                     if e.kind == "file" and (e.dev, e.ino) in sources]
        if results not in found:
            problems.append(f"{results} is missing")
        if problems:
            raise RecordRefused("copy", f"{dirs.project} is not a private copy of the checkpoint: {_listing(problems)}")
    except RecordRefused:
        raise
    except (solve_record.SolveRecordError, OSError) as exc:
        raise RecordRefused("copy", f"{type(exc).__name__}: {exc}; what was written stays in {dirs.root}, and the "
                                    "copy is never taken as complete") from exc
    log.info("staged %s and read it back against the seal (%d files, %d bytes; inventory sha256 %s)",
             staged.job_project, tree.files, tree.bytes, tree.inventory_sha256)
    log.info("copy: staged results folder %s device %d inode %d", dirs.project / results, found[results].dev,
             found[results].ino)
    return StagedRecord(staged=staged, results=dirs.project / results,
                        results_id=(found[results].dev, found[results].ino), receipt_copy=receipt_copy,
                        seal_copy=seal_copy, inventory_sha256=tree.inventory_sha256, aedt_sha256=seal["aedt_sha256"])


def _recorded_lattice_problems(recorded: Any, lattice: Any) -> list[str]:
    """How the reopened exit lattice differs from the record's ``exit_field`` {grid, step_mm, lattice_points}: both
    absent, or both present with the y_e and z_e bounds within the runner's node tolerance of the step
    (``array_plan.node_tol_mm``), the steps within ``dataset_v2.NODE_TOL`` of the recorded ones, and the node counts
    and the number of points exact (OR-058)."""
    grid = recorded.get("grid") if isinstance(recorded, Mapping) else None
    if grid is None and lattice is None:
        return []
    if grid is None:
        return [f"the record has no exit lattice, and the reopened exit face gives {list(lattice.counts)} nodes"]
    if lattice is None:
        return ["the record has an exit lattice, and the reopened run exports none"]
    try:
        lo = [float(grid[axis]["min"]) * 1e3 for axis in ("y_e", "z_e")]
        hi = [float(grid[axis]["max"]) * 1e3 for axis in ("y_e", "z_e")]
        counts = [grid[axis]["count"] for axis in ("y_e", "z_e")]
        step = [float(v) for v in recorded["step_mm"]]
        points = recorded["lattice_points"]
        if len(step) != 3 or not all(type(n) is int for n in [*counts, points]):
            raise ValueError("not three steps and whole counts")
    except (KeyError, TypeError, ValueError) as exc:
        return [f"the record's exit lattice {dict(recorded)!r} is malformed ({exc})"]
    problems = []
    for i, axis in enumerate((1, 2)):
        name, tol = ("y_e", "z_e")[i], array_plan.node_tol_mm(step[axis])
        if not (abs(lattice.lo_mm[axis] - lo[i]) <= tol and abs(lattice.hi_mm[axis] - hi[i]) <= tol):
            problems.append(f"the reopened lattice spans {lattice.lo_mm[axis]!r} to {lattice.hi_mm[axis]!r} mm along "
                            f"{name}, the record's {lo[i]!r} to {hi[i]!r} mm (tolerance {tol!r} mm)")
        if not abs(lattice.step_mm[axis] - step[axis]) <= dataset_v2.NODE_TOL * step[axis]:
            problems.append(f"the reopened lattice steps {lattice.step_mm[axis]!r} mm along {name}, the record's "
                            f"{step[axis]!r} mm")
        if lattice.counts[axis] != counts[i]:
            problems.append(f"the reopened lattice has {lattice.counts[axis]} nodes along {name}, the record's "
                            f"{counts[i]}")
    if lattice.lattice_points != points:
        problems.append(f"the reopened lattice has {lattice.lattice_points} points, the record's {points}")
    return problems


def prepare_from_record(cfg: RunConfig, dirs: JobDirs, hfss: Any, staged: StagedRecord, receipt: Mapping[str, Any],
                        versions: Mapping[str, Any], *, expected_lattice: Mapping | None = None) -> SolvedContext:
    """Reopen the staged solve in stage ``setup`` and rebuild the extraction context, setting up and solving nothing
    (OR-058): no mesh, facet, boundary, excitation, setup or sphere call. Names, wall facets and mesh settings come from
    the record, ``solve_s`` from its ``job.solve_time_s``, and the project provenance from its ``project`` block (the
    solve's staging), with ``job_project`` the new copy. ``versions`` are the session's, already found equal to the
    record's.

    The reopen checks come before anything is set on the design, each a ``RecordRefused`` in stage ``setup`` (the
    session has already refused a project that is not the job's copy, which ``run_from_record`` takes as one too): the
    results folder beside the copy is the one staged and verified (its device and inode, logged on a pass and named in
    the refusal); the record's run design exists, in mm; AEDT's solved variations of the record's solution are the
    record's (``variation_problems``); the faces and the gap solid are found, and the gap is vacuum; the exit face is
    described (a ``GeometryError`` of these three calls is refused, and no other); the exit face's lattice is the
    recorded one at the runner's tolerance, and in plan mode (``expected_lattice``) the plan's prediction; under schema
    2, the exit face's normal and the lattice's shape. Then the field type and the two named expressions are set as a
    fresh run sets them, which touches no solution (HF-052)."""
    from bbsim.extract import ExtractionContext, describe_exit_face, exit_grid
    from bbsim.geometry import GeometryError, select_faces
    from bbsim.hfss_setup import (
        EXIT_CS,
        add_exit_flux_expression,
        add_outgoing_power_expression,
        aedt_messages,
        far_field_sphere,
        set_total_fields,
        solved_variations,
    )
    from bbsim.inventory import object_record

    stop.mark_stage("setup")
    freq = cfg.solver.frequency_ghz
    exc = cfg.excitation
    solver, project = receipt["solver"], staged.staged
    run_design, solution = receipt["project"]["run_design"], solver["solution"]
    try:
        st = os.lstat(staged.results)
    except OSError as error:
        raise RecordRefused("setup", f"the staged results folder {staged.results} cannot be read: {error}") from error
    if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != staged.results_id:
        dev, ino = staged.results_id
        raise RecordRefused("setup", f"the results folder {staged.results} beside the opened copy is not the "
                                     f".aedtresults folder staged and verified against the seal: staged device {dev} "
                                     f"inode {ino}, found device {st.st_dev} inode {st.st_ino}")
    log.info("setup: results folder %s unchanged by the open: device %d inode %d", staged.results, st.st_dev,
             st.st_ino)
    if run_design not in hfss.design_list:
        raise RecordRefused("setup", f"the record's run design {run_design!r} is not in {project.job_project}; "
                                     f"designs: {list(hfss.design_list)}")
    if hfss.design_name != run_design:
        hfss.set_active_design(run_design)
    if hfss.modeler.model_units != "mm":
        raise RecordRefused("setup", f"the model units are {hfss.modeler.model_units!r}; the record's are mm")
    variations = solved_variations(hfss, solution)
    log.info("solved variations of %s: %s", solution, variations)
    problems = variation_problems(variations, solver["solved_variations"])
    if problems:
        raise RecordRefused("setup", f"the solved variations of {solution!r} in the reopened copy are not the "
                                     f"record's: {_listing(problems)}; a re-extraction never solves")
    try:
        entrance, exit_face = select_faces(hfss, cfg.geometry)
    except GeometryError as error:
        raise RecordRefused("setup", f"the reopened copy's entrance and exit faces: {error}") from error
    try:
        solid = object_record(hfss, cfg.geometry.object)
    except GeometryError as error:
        raise RecordRefused("setup", f"the reopened copy's gap solid: {error}") from error
    if not is_vacuum(solid["material"]):
        raise RecordRefused("setup", f"gap solid {solid['name']!r}: {vacuum_refusal(solid['material'])}")
    log.info("entrance face %s, exit face %s, material %s", entrance, exit_face, solid["material"])
    sphere = receipt["far_field"]["sphere"]             # the derived name (check_record_before_copy)
    grid = far_field_sphere(cfg.far_field, freq)[1]
    ctx = ExtractionContext(
        frequency_ghz=freq, solution=solution, sphere_name=sphere,
        phi_values=incident_angle_values(exc.phi_lower_deg, exc.phi_upper_deg, exc.phi_step_deg),
        theta_values=incident_angle_values(exc.theta_lower_deg, exc.theta_upper_deg, exc.theta_step_deg),
        grid=grid, exit_field=cfg.exit_field, exit_face=exit_face, exit_cs_name=EXIT_CS,
        exit_cs_x=cfg.geometry.exit_cs_x, exit_cs_y=cfg.geometry.exit_cs_y, scratch_dir=dirs.scratch,
        timeout_s=cfg.output.export_timeout_s, incoming_power_w=incoming_power_w(exc.ei_v_per_m, entrance.area_mm2),
    )
    try:
        face_geometry = describe_exit_face(hfss, ctx)
    except GeometryError as error:
        raise RecordRefused("setup", f"the reopened copy's exit face: {error}") from error
    lattice = exit_grid(face_geometry, cfg.exit_field) if cfg.exit_field.manual else None
    problems = _recorded_lattice_problems(receipt["exit_field"], lattice)
    if problems:
        raise RecordRefused("setup", "the reopened exit face's lattice is not the record's: " + "; ".join(problems))
    try:
        if expected_lattice is not None:
            _require_expected_lattice(face_geometry, lattice, expected_lattice)
        if cfg.output.schema == 2:
            _require_v2_exit_normal(cfg, exit_face)
            _require_v2_lattice(face_geometry.cross_section, lattice)
    except (RuntimeError, ValueError) as error:
        raise RecordRefused("setup", str(error)) from error
    if lattice is not None:
        log.info("exit lattice: %d points per incident angle, the record's (%s)", lattice.lattice_points,
                 face_geometry.bounds_method)
    set_total_fields(hfss)
    add_outgoing_power_expression(hfss)     # clears every named expression, so the flux comes after it
    add_exit_flux_expression(hfss)
    mesh = solver["initial_mesh_settings"]
    return SolvedContext(
        ctx=ctx, face_geometry=face_geometry, lattice=lattice, entrance=entrance, exit_face=exit_face, solid=solid,
        setup=solver["setup"], parametric=solver["parametric_sweep"], sphere=sphere, grid=grid,
        plane_wave=receipt["excitation"]["plane_wave"], wall_facets=solver["wall_facets"],
        mesh_inherited=mesh["inherited_from_base_design"], mesh_requested=mesh["requested"], variations=variations,
        messages=aedt_messages(hfss), solve_s=receipt["job"]["solve_time_s"], source=project.source,
        source_sha=project.source_sha, job_project=project.job_project, job_sha=project.job_sha,
        recorded_id=project.recorded_id, record=project.record, run_design=run_design, versions=dict(versions),
    )


def reuse_block(evidence: solve_record.SourceEvidence, staged: StagedRecord) -> dict[str, Any]:
    """The manifest's ``solver.solve_record`` (OR-058): the in-job receipt copy and the sha256 of the receipt read;
    the source's record and job; the solve's time, save, commit, checkout state, versions, host, Slurm job, AEDT
    process and launch lease as the record gives them; the in-job seal copy and the sha256 of the seal read; and the
    copied inventory's and ``.aedt``'s sha256, which the read-back found true of the copy."""
    receipt = evidence.receipt
    return solve_record.plain_data({
        "copy": str(staged.receipt_copy), "sha256": evidence.receipt_sha256,
        "source_record": str(Path(evidence.job_root) / solve_record.RECEIPT_NAME),
        "source_job": str(evidence.job_root),
        "solve_time_s": receipt["job"]["solve_time_s"], "saved_utc": receipt["solve"]["saved_utc"],
        "git_commit": receipt["git_commit"], "environment_state": receipt["environment_state"],
        "versions": receipt["versions"], "host": receipt["host"], "slurm": receipt["slurm"], "aedt": receipt["aedt"],
        "lease": receipt["lease"], "checkpoint_copy": str(staged.seal_copy), "checkpoint_sha256": evidence.seal_sha256,
        "copied_inventory_sha256": staged.inventory_sha256, "copied_aedt_sha256": staged.aedt_sha256,
    })


def run_from_record(evidence: solve_record.SourceEvidence, cfg: RunConfig, dirs: JobDirs, job_id: str,
                    reference: dict | None = None, *, aedt_temp: tempdir.TempSettings | None = None,
                    launch_timeout_s: float = DEFAULT_LAUNCH_TIMEOUT_S, environment: EnvironmentState | None = None,
                    expected_lattice: Mapping | None = None, plan_record: Mapping | None = None) -> Path:
    """Re-extract a solve from its record without solving: the path both routes take (OR-058, HF-059, HF-041,
    OR-027). ``evidence`` is the source's receipt and seal as the route read them once
    (``solve_record.read_source_evidence``); ``cfg`` and ``reference`` are the run's; ``dirs`` the new job's, empty.
    ``aedt_temp``, ``launch_timeout_s``, ``environment``, ``expected_lattice`` and ``plan_record`` are as for
    ``run_job``.

    1. Stage ``copy`` is marked first, so a stop in the checks below is recorded there and holds no lease (HF-059).
       A new job at or beneath its source is refused; then ``check_record_before_copy``; both before anything is
       written.
    2. ``stage_from_record``, in stage ``copy``: the evidence copies, then the private, verified copy.
    3. Stage ``launch`` is marked just before the session opens, so a stop while it writes its launch lease and waits
       for the guard's lock is recorded there, with that lease. One AEDT session on the copy with its own launch lease
       and no cores asked (HF-060); its refusal of an opened project that is not the copy (``OpenedProjectRefused``,
       raised as the session is entered) is a refusal in stage ``setup``, and nothing else it raises is mapped. Its
       ``aedt_versions`` must equal the record's ``versions`` in full before any export; then, under schema 2,
       ``_check_versions_for_reference``.
    4. ``prepare_from_record``, in stage ``setup``.
    5. ``extract_and_write`` in stage ``extraction``, with no re-export record and ``reuse`` the record's block
       (``reuse_block``): the sidecar comes from the unchanged builders, so its keys are a fresh run's; the
       convergence tables are exported fresh and qualified against the record's target (OR-027). Its save writes only
       the new copy.

    The new job never writes a ``solved.json``, seal or checkpoint of its own, so records never chain. Raises
    ``RecordRefused`` with its stage. Returns the manifest's path."""
    from bbsim.session import aedt_versions

    t_start = time.perf_counter()
    receipt = evidence.receipt
    stop.mark_stage("copy")         # the checks below read the installation: a stop there holds no lease (HF-059)
    _check_new_job_outside_source(dirs.root, evidence.job_root)
    check_record_before_copy(evidence, cfg, reference)
    environment = environment_state(REPO_ROOT) if environment is None else environment
    temp = tempdir.TempSettings() if aedt_temp is None else aedt_temp
    log.info("re-extraction of %s from its solve record (sha256 %s; solved in %s s, saved %s; the record names its job "
             "%s); nothing is solved", evidence.job_root, evidence.receipt_sha256, receipt["job"]["solve_time_s"],
             receipt["solve"]["saved_utc"], receipt["job"]["root"])
    staged = stage_from_record(evidence, dirs)
    reuse = reuse_block(evidence, staged)
    stop.mark_stage("launch")       # the session writes its lease, then waits for the guard's lock (HF-059, HF-058)
    with ExitStack() as entered:
        try:
            session = entered.enter_context(open_session(
                staged.job_project, receipt["project"]["run_design"], cfg.project.aedt_version, dirs, temp,
                launch_timeout_s, cores=None))                              # no solve here (HF-060)
        except OpenedProjectRefused as exc:
            raise RecordRefused("setup", str(exc)) from exc
        versions = aedt_versions(session.hfss)
        log.info("versions: %s", versions)
        if versions != receipt["versions"]:
            raise RecordRefused("launch", f"the session's versions {versions} are not the record's "
                                          f"{receipt['versions']}: the sidecar's versions must be true of the solve "
                                          "and of the extraction")
        if cfg.output.schema == 2:
            try:
                _check_versions_for_reference(reference, versions)
            except ValueError as exc:
                raise RecordRefused("launch", str(exc)) from exc
        solved = prepare_from_record(cfg, dirs, session.hfss, staged, receipt, versions,
                                     expected_lattice=expected_lattice)
        return extract_and_write(cfg, dirs, job_id, session.hfss, solved, t_start, reference, None,
                                 environment=environment, session=session, plan_record=plan_record, reuse=reuse)


def check_guard_before_job() -> dict:
    """The licence guard this run starts AEDT under (OR-045, HF-057), checked before any job directory exists:
    ``BBSIM_LICENCE_GUARD`` naming the shared guard and, when set, ``BBSIM_GUARD_RESERVATION`` naming this job's own
    reservation (``licence_guard.check_job_guard``). Raises ``licence_guard.GuardError``; the session checks again
    when it takes its launch lease."""
    return licence_guard.check_job_guard()


def _guard_log_line(found: Mapping[str, Any]) -> str:
    reservation = found.get("reservation") or "none (the session takes a direct one-slot reservation)"
    return f"licence guard {found.get('root')}, reservation {reservation}"


_FROM_SOLVED_EXCLUDES = (("--config", "config"), ("--frequency-ghz", "frequency_ghz"), ("--cores", "cores"),
                         ("--output-root", "output_root"), ("--project", "project"), ("--polarizations", "polarizations"),
                         ("--aedt-version", "aedt_version"))


def _environment_log_line(environment: EnvironmentState) -> str:
    dirty = " with uncommitted changes to tracked files" if environment.dirty else ""
    return f"code {REPO_ROOT} at {environment.commit}{dirty}; PyAEDT {environment.pyaedt_version}"


def _run_logged(what: str, run: Callable[[], Path]) -> int:
    """Run the job and log how it ended: 0 with the manifest's path last, 1 on an error (a re-extraction's refusal
    logged with its stage), and ``SystemExit`` (a stop's 143 or 138, HF-059) logged and raised again once the
    session's own way out has run."""
    try:
        manifest = run()
    except SystemExit as exc:
        _log_system_exit(what, exc)
        raise
    except RecordRefused as exc:    # from the record core, in the new job: its stage says where (OR-058)
        log.error("%s; nothing was solved, the source job was not written, and what this job wrote stays in it", exc)
        return 1
    except Exception:  # noqa: BLE001 - report and exit non-zero; the session is already released
        log.exception("%s failed", what)
        return 1
    log.info("done; manifest at %s", manifest)
    return 0


def _receipt_alone(job: Path) -> dict:
    """A source's ``solved.json`` where its seal is gone (a passed config run's delete, OR-058), read without following
    a link at its last component: a JSON object of the solve record's schema, or ``ValueError``."""
    path = job / solve_record.RECEIPT_NAME
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        data = f.read()
    try:
        receipt = json.loads(data)
    except ValueError as exc:
        raise ValueError(f"{path} is not JSON: {exc}") from exc
    if not isinstance(receipt, dict) or receipt.get("schema") != solve_record.SCHEMA:
        found = receipt.get("schema") if isinstance(receipt, dict) else type(receipt).__name__
        raise ValueError(f"{path} is not a solve record of schema {solve_record.SCHEMA} (found {found!r})")
    return receipt


def _plan_receipt_refusal(receipt: Mapping[str, Any], job: Path) -> None:
    if receipt.get("plan") is not None:
        raise ValueError(f"the solve record of {job} names a plan ({receipt['plan']!r}): a plan task's solve is "
                         "re-extracted through its plan, never by --from-solved")


def _check_source_lease(receipt: Mapping[str, Any], guard: Mapping[str, Any]) -> None:
    problems = solve_record.source_lease_problems(receipt, guard["root"])
    if problems:
        raise ValueError(f"the source's launch lease does not clear its solve for re-extraction: {_listing(problems)}")


def _legacy_source(job: Path, guard: Mapping[str, Any]) -> SourceJob:
    """--from-solved, plain, on a job holding both ``manifest.json`` and ``solved.json`` (OR-058): its receipt read and
    checked first (with its seal, when the seal is there: a passed run's seal and checkpoint are deleted), a plan's
    refused, and its launch lease found released for its own launch; then the manifest, and the dataset complete (its
    sidecar there, and every file it lists, and only those, as it records them). A manifest or sidecar never bypasses
    a malformed receipt, a held lease or a seal that does not bind its receipt; an incomplete dataset is refused,
    naming --solve-record."""
    from bbsim.acceptance_gate import InputCapture, sidecar_file_problems

    if os.path.lexists(job / solve_record.SEAL_NAME):
        receipt = solve_record.read_source_evidence(job).receipt
    else:
        receipt = _receipt_alone(job)
    _plan_receipt_refusal(receipt, job)
    _check_source_lease(receipt, guard)
    try:
        source = load_source_job(job)
        sidecar_path = job / dataset_record_name(source.config.project.dataset_id, source.config.solver.frequency_ghz)
        sidecar = json.loads(sidecar_path.read_text())
        problems = sidecar_file_problems(job, sidecar, InputCapture())
    except (OSError, ValueError) as exc:
        problems = [f"{type(exc).__name__}: {exc}"]
    if problems:
        raise ValueError(f"{job} holds a solve record and is not a complete legacy-compatible dataset "
                         f"({_listing(problems)}); re-extract it from its solve record with --solve-record")
    return source


def _main_from_solved(args: argparse.Namespace, cleanup: ExitStack) -> int:
    given = [flag for flag, attr in _FROM_SOLVED_EXCLUDES if getattr(args, attr) is not None]
    if given:
        print(f"refused: --from-solved takes its configuration from the source job's manifest or solve record; drop "
              f"{', '.join(given)}", file=sys.stderr)
        return 2
    if not args.job_id:
        print("refused: --from-solved needs --job-id, the fresh job beside the source (for example tight1_v2)",
              file=sys.stderr)
        return 2
    source_dir = Path(os.path.abspath(args.from_solved))        # as the run spells it, never resolved (OR-058)
    has_manifest = os.path.lexists(source_dir / "manifest.json")
    has_receipt = os.path.lexists(source_dir / solve_record.RECEIPT_NAME)
    if args.solve_record or (has_receipt and not has_manifest):
        return _main_from_record(args, cleanup, source_dir)
    if not has_manifest:
        print(f"refused before the job started: {source_dir} holds neither manifest.json nor "
              f"{solve_record.RECEIPT_NAME}: --from-solved needs a finished job or a recorded solve", file=sys.stderr)
        return 2
    reference = None
    try:
        guard = check_guard_before_job() if has_receipt else None
        source = _legacy_source(source_dir, guard) if has_receipt else load_source_job(source_dir)
        if args.column_order_reference is not None:
            reference = load_reference(args.column_order_reference)
        check_before_copy(source, reference)
        guard = guard if guard is not None else check_guard_before_job()
        environment = environment_state(REPO_ROOT)
        dirs = reexport_job_dirs(source, args.job_id)
    except (OSError, ValueError, ImportError, licence_guard.GuardError, EnvironmentStateError,
            solve_record.SolveRecordError) as exc:
        print(f"refused before the job started: {exc}", file=sys.stderr)
        return 2
    _ending.job_root = dirs.root
    cleanup.callback(_setup_logging(dirs.logs / "run.log", args.log_level))
    write_json(dirs.root / "effective_config.json", config_to_dict(source.config))
    log.info("job %s -> %s: schema-2 re-export of %s, no solve", args.job_id, dirs.root, source.job_dir)
    log.info(_guard_log_line(guard))
    (log.warning if environment.dirty else log.info)(_environment_log_line(environment))
    if reference is not None:
        log.info("column-order reference from %s (%s, %s)", args.column_order_reference, reference.get("source_job"),
                 reference.get("aedt_version"))
    return _run_logged("re-export", functools.partial(
        run_from_solved, source, dirs, args.job_id, reference, aedt_temp=args.temp_settings,
        launch_timeout_s=args.launch_timeout_s, environment=environment))


def _record_config(receipt: Mapping[str, Any]) -> RunConfig:
    """The run's config: the solve record's own, built unchanged (``build_config``), so it is the record's by
    construction (OR-058)."""
    raw = receipt.get("config")
    if not isinstance(raw, Mapping):
        raise ValueError(f"the solve record has no config block (config {raw!r})")
    try:
        return build_config(copy.deepcopy(dict(raw)))
    except (TypeError, AttributeError, KeyError) as exc:
        raise ValueError(f"the solve record's config cannot be built: {type(exc).__name__}: {exc}") from exc


def _check_record_route(cfg: RunConfig, receipt: Mapping[str, Any], source_dir: Path) -> None:
    """What the config route refuses of a solve record from its fields alone (OR-058): a plan's; an acceptance a config
    run's re-extraction cannot be judged by (array_run is a plan task's; reexport_check judges a plain re-export
    against its source); under schema 1, which a schema-1 record keeps, any acceptance but none, since the others need
    a schema-2 sidecar; no frequency; a source not in its dataset folder, where the new job goes."""
    _plan_receipt_refusal(receipt, source_dir)
    kind = cfg.acceptance.kind
    if kind in ("array_run", "reexport_check"):
        why = ("belongs to a job-array task" if kind == "array_run"
               else "judges a plain re-export against its source, and a re-extraction from a solve record is judged "
                    "by the kind its config declares")
        raise ValueError(f"the solve record's config declares acceptance {kind!r}, which {why}")
    if cfg.output.schema == 1 and kind != "none":
        raise ValueError(f"the solve record is schema 1, and re-extracts as schema 1, but its config declares "
                         f"acceptance {kind!r}, which needs a schema-2 sidecar")
    if cfg.solver.frequency_ghz is None:
        raise ValueError("the solve record's config records no solver.frequency_ghz: a finished solve records its own")
    folder = f"{cfg.project.dataset_id}_{frequency_label(cfg.solver.frequency_ghz)}"
    if source_dir.parent.name != folder:
        raise ValueError(f"the source job {source_dir} is not in its dataset folder {folder}/, where the new job goes")


def _check_reference_against_record(cfg: RunConfig, receipt: Mapping[str, Any], reference: Mapping | None) -> None:
    """A supplied column-order reference against what the solve used (HF-041, OR-058): schema 1 takes none; a schema-2
    solve that measured its own (the reference job) takes none and measures a fresh one; a schema-2 solve that used a
    shared one takes the identical canonical object, refused when missing or changed."""
    recorded = receipt.get("column_order_reference")
    if cfg.output.schema != 2:
        if reference is not None:
            raise ValueError("a column-order reference applies to schema 2 only; this solve record is schema 1, which "
                             "a re-extraction keeps, and which neither requires nor applies one")
        if recorded is not None:
            raise ValueError(f"the schema-1 solve record carries a column_order_reference {recorded!r}; schema 1 has "
                             "none")
        return
    if not isinstance(recorded, Mapping) or recorded.get("method") not in ("reference", "shared_exporter"):
        raise ValueError(f"the schema-2 solve record's column_order_reference {recorded!r} names no method")
    if recorded["method"] == "reference":
        if reference is not None:
            raise ValueError("the solve measured its own column-order reference, so a supplied "
                             "--column-order-reference is unexpected: the re-extraction measures a fresh one, as the "
                             "solve did")
        return
    if reference is None:
        raise ValueError(f"the solve used the column-order reference of {recorded.get('source_job')!r}, and none is "
                         "supplied: the reference is missing; give the identical object with --column-order-reference")
    if _reference_block(cfg, reference) != dict(recorded):
        raise ValueError(f"the supplied column-order reference (of {reference.get('source_job')!r}) has changed from "
                         f"the one the solve used (of {recorded.get('source_job')!r}): a re-extraction takes the "
                         "identical canonical object")


def _check_checkout_for_record(environment: EnvironmentState, receipt: Mapping[str, Any]) -> None:
    """A config solve is re-extracted only from a checkout clean at its solve's commit, and only if that solve ran clean
    (OR-058)."""
    commit = receipt.get("git_commit")
    if environment.dirty:
        raise ValueError(f"this checkout ({REPO_ROOT} at {environment.commit}) has uncommitted changes to tracked "
                         f"files: a config solve is re-extracted only from a checkout clean at its solve's commit "
                         f"{commit}")
    if environment.commit != commit:
        raise ValueError(f"this checkout is at {environment.commit}, not at the solve's commit {commit}: a config "
                         "solve is re-extracted only from a checkout clean at that commit")
    state = receipt.get("environment_state")
    if not isinstance(state, Mapping) or state.get("dirty") is not False:
        raise ValueError(f"the solve ran from a checkout with uncommitted changes, or its record does not say it ran "
                         f"clean (environment_state {state!r}): its code cannot be checked out again")


def _main_from_record(args: argparse.Namespace, cleanup: ExitStack, source_dir: Path) -> int:
    """--from-solved from a solve record (OR-058, HF-059): the source's receipt and seal read once
    (``read_source_evidence``); every refusal before the new job exists, exit 2 (the digests given, the route's own
    checks, the reference, the core's pre-copy checks, the guard, the source lease, the checkout, the checkpoint's
    structure, the new job's place); then the new job beside the source, and the core, entered only through
    ``run_from_record``. The source path is kept as given."""
    reference = None
    try:
        evidence = solve_record.read_source_evidence(source_dir)
        for flag, given, read, name in (
                ("--solve-record-sha256", args.solve_record_sha256, evidence.receipt_sha256, solve_record.RECEIPT_NAME),
                ("--solve-checkpoint-sha256", args.solve_checkpoint_sha256, evidence.seal_sha256,
                 solve_record.SEAL_NAME)):
            if given is not None and given != read:
                raise ValueError(f"{flag} {given} is not the sha256 of {source_dir / name} as read ({read})")
        receipt = evidence.receipt
        cfg = _record_config(receipt)
        _check_record_route(cfg, receipt, source_dir)
        if args.column_order_reference is not None:
            reference = load_reference(args.column_order_reference)
        _check_reference_against_record(cfg, receipt, reference)
        if reference is not None:
            _check_reference_before_aedt(reference)
        check_record_before_copy(evidence, cfg, reference)
        guard = check_guard_before_job()
        _check_source_lease(receipt, guard)
        environment = environment_state(REPO_ROOT)
        _check_checkout_for_record(environment, receipt)
        solve_record.verify_tree(source_dir / solve_record.CHECKPOINT_DIR, evidence.seal, hashes=False)
        output_root = source_dir.parent.parent
        _check_new_job_outside_source(job_root(output_root, cfg.project.dataset_id, cfg.solver.frequency_ghz,
                                               args.job_id), source_dir)
        dirs = create_job_dirs(output_root, cfg.project.dataset_id, cfg.solver.frequency_ghz, args.job_id)
    except (OSError, ValueError, ImportError, licence_guard.GuardError, EnvironmentStateError,
            solve_record.SolveRecordError) as exc:
        print(f"refused before the job started: {exc}", file=sys.stderr)
        return 2
    _ending.job_root = dirs.root
    cleanup.callback(_setup_logging(dirs.logs / "run.log", args.log_level))
    write_json(dirs.root / "effective_config.json", config_to_dict(cfg))
    log.info("job %s -> %s: schema-%d re-extraction of %s from its solve record, no solve", args.job_id, dirs.root,
             cfg.output.schema, source_dir)
    log.info("the source as given is %s; its solve record names its job %s", source_dir, receipt["job"]["root"])
    log.info(_guard_log_line(guard))
    log.info(_environment_log_line(environment))
    if reference is not None:
        log.info("column-order reference from %s (%s, %s)", args.column_order_reference, reference.get("source_job"),
                 reference.get("aedt_version"))
    return _run_logged("re-extraction", functools.partial(
        run_from_record, evidence, cfg, dirs, args.job_id, reference, aedt_temp=args.temp_settings,
        launch_timeout_s=args.launch_timeout_s, environment=environment))


# --- plan mode: one task of a frozen job-array plan (HF-057, OR-037, OR-045, HF-058) ---------------------------------

class PlanRefused(ValueError):
    """A plan-mode task refused by its pre-flight, before any job directory or AEDT exists (exit 2)."""


@dataclass(frozen=True)
class TaskContext:
    """What ``plan_preflight`` verified and the run uses: the plan (parsed from the bytes whose sha256 was checked),
    the task's index and record, its run configuration (``array_plan.task_config`` of the captured config bytes), the
    column-order reference parsed from its checked bytes (None for a probe), the job id and directory, the plan's
    predicted exit lattice, the policy, the code checkout's state, the temp-directory settings and launch timeout, the
    guard and reservation (``licence_guard.check_job_guard``) and the warnings to log once the job's log exists."""

    plan: dict
    index: int
    cfg: RunConfig
    reference: dict | None
    job_id: str
    expected_lattice: dict
    policy: str
    state: EnvironmentState
    plan_path: Path
    plan_sha256: str
    task: dict
    aedt_temp: tempdir.TempSettings
    launch_timeout_s: float
    guard: dict
    job_root: Path
    array_job_id: str | None = None
    warnings: tuple[str, ...] = ()

    @property
    def plan_record(self) -> dict:
        """The plan block of the manifest and ``start.json``: {path, sha256, index}."""
        return {"path": str(self.plan_path), "sha256": self.plan_sha256, "index": self.index}


def _plan_entry(plan: Mapping, name: str) -> Mapping:
    entry = plan.get(name)
    if not isinstance(entry, Mapping):
        raise PlanRefused(f"the plan's {name} must be an object, got {entry!r}")
    return entry


def _absolute(value: object, what: str) -> Path:
    if not isinstance(value, str) or not os.path.isabs(value):
        raise PlanRefused(f"the plan's {what} must be an absolute path, as every path a plan records is, got {value!r}")
    return Path(value)


def _frozen_bytes(entry: Mapping, what: str) -> tuple[Path, bytes]:
    """A plan input copy's bytes, read once, which must have the sha256 the plan records."""
    copy = _absolute(entry.get("copy"), f"{what}.copy")
    try:
        data = copy.read_bytes()
    except OSError as exc:
        raise PlanRefused(f"the plan's {what} copy {copy} cannot be read ({exc})") from None
    digest = hashlib.sha256(data).hexdigest()
    if digest != entry.get("sha256"):
        raise PlanRefused(f"the plan's {what} copy {copy} has sha256 {digest}, the plan records "
                          f"{entry.get('sha256')!r}: it changed after the plan was made")
    return copy, data


def _resolve_index(index: int | None, env: Mapping[str, str]) -> int:
    value = env.get("SLURM_ARRAY_TASK_ID")
    if value:
        if not _DIGITS.fullmatch(value):
            raise PlanRefused(f"SLURM_ARRAY_TASK_ID={value!r} is not a task index")
        if index is not None and index != int(value):
            raise PlanRefused(f"--plan-index {index} disagrees with SLURM_ARRAY_TASK_ID={value}")
        return int(value)
    if index is None:
        raise PlanRefused("no task index: give --plan-index N, or run as a task of the plan's array "
                          "(SLURM_ARRAY_TASK_ID)")
    return index


def _check_code(plan: Mapping) -> EnvironmentState:
    """The plan's code: the checkout this module was imported from, at the plan's commit with no change to a tracked
    file, and the plan's PyAEDT (``manifest.environment_state``, whose git error or timeout refuses)."""
    code = _plan_entry(plan, "code")
    repo = _absolute(code.get("repo"), "code.repo")
    try:
        same = os.path.samefile(repo, REPO_ROOT)
    except OSError:
        same = False
    if not same:
        raise PlanRefused(f"the plan's code {repo} is not the checkout this runner was imported from ({REPO_ROOT}): "
                          "the task must run the plan's own worktree")
    state = environment_state(repo)
    if state.commit != code.get("commit"):
        raise PlanRefused(f"the code {repo} is at {state.commit}, not the plan's commit {code.get('commit')!r}: its "
                          "HEAD moved after the plan was made")
    if state.dirty:
        raise PlanRefused(f"the code {repo} has uncommitted changes to tracked files; the task runs the plan's commit")
    if state.pyaedt_version != code.get("pyaedt_version"):
        raise PlanRefused(f"PyAEDT {state.pyaedt_version} is installed, and the plan was made with "
                          f"{code.get('pyaedt_version')!r}")
    return state


def _check_record(plan: Mapping, cfg: RunConfig) -> None:
    """The mapping record frozen beside the project copy: the plan's bytes, the record ``stage_project`` reads, and it
    confirms the plan's dataset for the config's design and object. A single run only warns without one (HF-057)."""
    from bbsim.mapping import recorded_dataset_id

    project = _plan_entry(plan, "project")
    entry = project.get("record")
    if not isinstance(entry, Mapping):
        raise PlanRefused(f"the plan's project records no frozen mapping record {{source, copy, sha256}}, got "
                          f"{entry!r}")
    copy, _ = _frozen_bytes(entry, "project.record")
    try:
        recorded, found = recorded_dataset_id(cfg.project.path, cfg.project.design, cfg.geometry.object)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PlanRefused(f"the record beside the project copy {cfg.project.path} cannot be read "
                          f"({type(exc).__name__}: {exc})") from None
    if found is None or Path(found).resolve() != copy.resolve():
        raise PlanRefused(f"the record beside the project copy {cfg.project.path} is {found}, not the plan's frozen "
                          f"record {copy}")
    if recorded != plan.get("dataset_id"):
        raise PlanRefused(f"the frozen record {copy} gives {recorded!r} for {cfg.project.design}/{cfg.geometry.object}, "
                          f"not the plan's dataset {plan.get('dataset_id')!r}")


def _check_policy(plan: Mapping, policy: str, cfg: RunConfig, reference: Mapping | None) -> None:
    if cfg.acceptance.kind != "array_run":
        raise PlanRefused(f"the task config's acceptance kind is {cfg.acceptance.kind!r}, not 'array_run'")
    if cfg.project.dataset_id != plan.get("dataset_id"):
        raise PlanRefused(f"the task config's dataset_id {cfg.project.dataset_id!r} is not the plan's "
                          f"{plan.get('dataset_id')!r}")
    pols = sorted(cfg.output.polarizations)
    if policy == "production":
        if cfg.output.schema != 2 or pols != [0, 1] or reference is None:
            raise PlanRefused(f"a production plan runs schema 2, both polarizations, with the HF-041 column-order "
                              f"reference; this task's config writes schema {cfg.output.schema}, polarizations {pols}, "
                              f"and the plan records {'a' if reference is not None else 'no'} reference")
        return
    exc = cfg.excitation
    keys = (len(incident_angle_values(exc.theta_lower_deg, exc.theta_upper_deg, exc.theta_step_deg))
            * len(incident_angle_values(exc.phi_lower_deg, exc.phi_upper_deg, exc.phi_step_deg)))
    if cfg.output.schema != 1 or pols != [0] or keys != 1:
        raise PlanRefused(f"a probe plan runs the schema-1 single-angle diagnostic, one key and Ephi=0 exported "
                          f"(HF-058); this task's config writes schema {cfg.output.schema}, polarizations {pols}, "
                          f"{keys} keys")


def _check_lattice(task: Mapping, cfg: RunConfig, index: int) -> dict:
    """The task's effective step along l, at most c/(4f) (OR-048), and its recorded lattice, the frozen rectangle's
    HF-045 lattice at that step (``array_plan.predict_exit_lattice``, the planner's own). Returns the recorded one."""
    frequency = task.get("frequency_ghz")
    effective = task.get("effective_l_resolution_mm")
    try:
        limit = frequency_grid.max_l_step_mm(frequency)
        if isinstance(effective, bool) or not isinstance(effective, (int, float)) or not effective > 0:
            raise ValueError(f"effective_l_resolution_mm {effective!r} is not a positive step")
        if effective > limit:
            raise ValueError(f"its effective step along l {effective!r} mm exceeds c/(4f) = {limit:.7g} mm at "
                             f"{frequency!r} GHz (OR-048)")
        predicted = json.loads(json.dumps(array_plan.predict_exit_lattice(cfg, effective)))
    except (frequency_grid.GridError, ValueError) as exc:
        raise PlanRefused(f"task {index}: {exc}") from None
    recorded = task.get("lattice")
    if recorded != predicted:
        try:
            detail = array_plan.lattice_problems("the frozen rectangle's HF-045 lattice", predicted["lo_mm"],
                                                 predicted["hi_mm"], predicted["step_mm"], predicted["counts"],
                                                 *lattice_record(recorded))
        except ValueError as exc:
            detail = [str(exc)]
        raise PlanRefused(f"task {index}'s recorded lattice {recorded!r} is not the frozen rectangle's HF-045 lattice "
                          f"{predicted!r}" + (f": {'; '.join(detail)}" if detail else ""))
    if task.get("l_step_mm") != predicted["step_mm"][1] or predicted["step_mm"][1] > limit:
        raise PlanRefused(f"task {index}'s l_step_mm {task.get('l_step_mm')!r} is not its lattice's fitted step along "
                          f"l {predicted['step_mm'][1]!r} mm, at most c/(4f) = {limit:.7g} mm (OR-048)")
    return recorded


def _check_guard(plan: Mapping, env: Mapping[str, str]) -> tuple[dict, str | None]:
    """The plan's guard is the shared one every launch lease takes (OR-045), named by ``BBSIM_LICENCE_GUARD``; an
    array task runs under its own ``array`` reservation, bound to its array job (``licence_guard.check_job_guard``)."""
    guard_dir = _absolute(plan.get("guard_dir"), "guard_dir")
    try:
        here, shared = guard_dir.resolve(strict=True), Path(licence_guard.DEFAULT_ROOT).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PlanRefused(f"the plan's guard {guard_dir} or the shared guard {licence_guard.DEFAULT_ROOT} cannot be "
                          f"reached ({exc})") from None
    if here != shared:
        raise PlanRefused(f"the plan's guard_dir {guard_dir} is not the shared guard {shared}, whose launch lease every "
                          "AEDT session takes (OR-045)")
    array_job = env.get("SLURM_ARRAY_JOB_ID") or None
    if array_job is not None and not _DIGITS.fullmatch(array_job):
        raise PlanRefused(f"SLURM_ARRAY_JOB_ID={array_job!r} is not a job id")
    found = licence_guard.check_job_guard(kinds=("array",) if array_job else None, env=env, root=guard_dir)
    return found, array_job


def plan_preflight(plan_path: Path, plan_sha256: str, index: int | None, env: Mapping[str, str]) -> TaskContext:
    """Every check of a job-array task before a job directory or AEDT exists (the module docstring's list), reading
    the plan's bytes and each frozen input's once and the job's variables from ``env`` only. Raises ``PlanRefused``,
    ``licence_guard.GuardError``, ``EnvironmentStateError``, ``ImportError`` (no PyAEDT) or another ``ValueError``
    (a config the overrides cannot build), each a refusal (exit 2)."""
    plan_path = Path(os.path.abspath(plan_path))
    try:
        data = plan_path.read_bytes()
    except OSError as exc:
        raise PlanRefused(f"the plan {plan_path} cannot be read ({exc})") from None
    digest = hashlib.sha256(data).hexdigest()
    if digest != plan_sha256:
        raise PlanRefused(f"the plan {plan_path} has sha256 {digest}, not the {plan_sha256} this task was given")
    try:
        plan = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PlanRefused(f"the plan {plan_path} is not JSON ({exc})") from None
    if not isinstance(plan, dict) or plan.get("schema") != array_plan.PLAN_SCHEMA:
        raise PlanRefused(f"the plan {plan_path} is not a {array_plan.PLAN_SCHEMA} plan")
    index = _resolve_index(index, env)
    tasks = plan.get("tasks") if isinstance(plan.get("tasks"), list) else []
    found = [t for t in tasks if isinstance(t, dict) and type(t.get("index")) is int and t["index"] == index]
    if len(found) != 1:
        raise PlanRefused(f"the plan holds {len(found)} records of task {index}, not 1")
    task = found[0]
    policy = plan.get("policy")
    if policy not in ("production", "probe") or plan.get("probe") is not (policy == "probe"):
        raise PlanRefused(f"the plan's policy {policy!r} and probe flag {plan.get('probe')!r} are not production or "
                          "probe")
    if plan.get("acceptance_kind") != "array_run":
        raise PlanRefused(f"the plan's acceptance_kind is {plan.get('acceptance_kind')!r}, not 'array_run'")

    state = _check_code(plan)
    _, config_bytes = _frozen_bytes(_plan_entry(plan, "config"), "config")
    project = _plan_entry(plan, "project")
    project_copy = _absolute(project.get("copy"), "project.copy")
    try:
        project_sha = sha256_file(project_copy)
    except OSError as exc:
        raise PlanRefused(f"the plan's project copy {project_copy} cannot be read ({exc})") from None
    if project_sha != project.get("sha256"):
        raise PlanRefused(f"the plan's project copy {project_copy} has sha256 {project_sha}, the plan records "
                          f"{project.get('sha256')!r}: it changed after the plan was made")
    reference = None
    entry = plan.get("column_order_reference")
    if policy == "probe" and entry is not None:
        raise PlanRefused("a probe plan records no column-order reference (its schema-1 output neither needs nor "
                          f"applies one), and this one records {entry!r}")
    if policy == "production":
        if not isinstance(entry, Mapping):
            raise PlanRefused("a production plan records the HF-041 column-order reference its schema-2 runs embed, "
                              "and this one records none")
        _, reference_bytes = _frozen_bytes(entry, "column_order_reference")
        try:
            reference = json.loads(reference_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PlanRefused(f"the plan's column-order reference copy is not JSON ({exc})") from None
        if not isinstance(reference, dict):
            raise PlanRefused("the plan's column-order reference copy is not a JSON object")
        dataset_v2.check_reference_before_aedt(reference, state.pyaedt_version, REPO_ROOT)
    try:
        raw = tomllib.loads(config_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PlanRefused(f"the plan's config copy is not TOML ({exc})") from None
    cfg = array_plan.task_config(plan, index, raw_config=raw)
    _check_record(plan, cfg)
    _check_policy(plan, policy, cfg, reference)
    check_before_aedt(cfg, reference)
    expected_lattice = _check_lattice(task, cfg, index)
    try:
        temp = tempdir.TempSettings(**task["aedt_temp"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PlanRefused(f"task {index}'s aedt_temp {task.get('aedt_temp')!r} cannot be used: {exc}") from None
    aedt = _plan_entry(plan, "aedt")
    try:
        launch_timeout_setting(aedt.get("launch_timeout_s"))
    except ValueError as exc:
        raise PlanRefused(f"the plan's aedt.launch_timeout_s: {exc}") from None

    warnings = []
    cpus = env.get("SLURM_CPUS_PER_TASK")
    if cpus:
        if not _DIGITS.fullmatch(cpus):
            raise PlanRefused(f"SLURM_CPUS_PER_TASK={cpus!r} is not a number of CPUs")
        if int(cpus) < cfg.solver.cores:
            raise PlanRefused(f"SLURM_CPUS_PER_TASK = {cpus}, fewer than the plan's {cfg.solver.cores} cores")
        if int(cpus) > cfg.solver.cores:
            warnings.append(f"SLURM_CPUS_PER_TASK = {cpus}, more than the plan's {cfg.solver.cores} cores; the solve "
                            f"uses {cfg.solver.cores}")
    attach = [name for name in ATTACH_VARIABLES if name in env]
    if attach:
        raise PlanRefused(f"{', '.join(attach)} set: PyAEDT 1.7.0 would attach to that desktop instead of starting "
                          "its own; the array script unsets every PYAEDT_* variable")
    guard, array_job = _check_guard(plan, env)
    job_id = f"a{array_job}_{index}" if array_job else f"{default_job_id(env)}_{index}"
    root = job_root(cfg.output.root, cfg.project.dataset_id, cfg.solver.frequency_ghz, job_id)
    if os.path.lexists(root):
        raise PlanRefused(f"the job directory {root} already exists")
    return TaskContext(plan=plan, index=index, cfg=cfg, reference=reference, job_id=job_id,
                       expected_lattice=expected_lattice, policy=policy, state=state, plan_path=plan_path.resolve(),
                       plan_sha256=digest, task=task, aedt_temp=temp,
                       launch_timeout_s=float(aedt.get("launch_timeout_s")), guard=guard, job_root=root,
                       array_job_id=array_job, warnings=tuple(warnings))


def slurm_time_limit(job_id: str | None) -> dict:
    """The job's ``TimeLimit`` as ``scontrol show job`` reports it, for ``start.json``: {value, error}. Never raises:
    a record must not stop the run."""
    if not job_id:
        return {"value": None, "error": "not in a Slurm job (no SLURM_JOB_ID)"}
    if not _DIGITS.fullmatch(job_id):
        return {"value": None, "error": f"SLURM_JOB_ID={job_id!r} is not a job id"}
    try:
        run = subprocess.run(["scontrol", "show", "job", job_id], capture_output=True, text=True,
                             timeout=SCONTROL_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"value": None, "error": f"scontrol could not run ({exc})"}
    match = re.search(r"\bTimeLimit=(\S+)", run.stdout)
    if run.returncode != 0 or match is None:
        return {"value": None, "error": f"scontrol show job {job_id} exited {run.returncode} without a TimeLimit "
                                        f"({run.stderr.strip()[:200]})"}
    return {"value": match.group(1), "error": None}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_atomic(path: Path, data: Any) -> None:
    """``data`` as JSON at ``path`` through a temporary file in the same directory and ``os.replace``, so a reader never
    sees part of it."""
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        write_json(tmp, data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def start_record(task: TaskContext, dirs: JobDirs, argv: Sequence[str], env: Mapping[str, str]) -> dict:
    """``start.json``, written in the job before AEDT starts: the plan and task, the job, the Slurm context and time
    limit, the host, process and temp directory, the code, PyAEDT and its settings files, AEDT's temp mode, the guard."""
    home_settings = Path.home() / "pyaedt_settings.yaml"
    local = env.get("PYAEDT_LOCAL_SETTINGS_PATH") or None
    return {
        "plan": task.plan_record, "frequency_ghz": task.task.get("frequency_ghz"), "label": task.task.get("label"),
        "class": task.task.get("class"), "job_id": task.job_id, "job_root": str(dirs.root),
        "slurm": {name: env.get(name) for name in START_SLURM_VARIABLES},
        "time_limit": slurm_time_limit(env.get("SLURM_JOB_ID")),
        "host": socket.gethostname(), "pid": os.getpid(), "tmpdir": env.get("TMPDIR"), "argv": list(argv),
        "executable": sys.executable, "code": {"repo": task.plan["code"]["repo"], "commit": task.state.commit},
        "pyaedt_version": task.state.pyaedt_version,
        "pyaedt_settings": {"home_settings": str(home_settings), "home_settings_exists": home_settings.is_file(),
                            "local_settings_path": local,
                            "local_settings_exists": bool(local) and Path(local).exists()},
        "aedt_temp": {"mode": task.aedt_temp.mode,
                      "requested": tempdir.requested_directory(task.aedt_temp, dirs.root)},
        "guard": {"root": task.guard.get("root"), "reservation": task.guard.get("reservation")},
        "created_utc": _utc_now(),
    }


def done_record(task: TaskContext, manifest_path: Path, report: Path, passed: bool) -> dict:
    """``done.json``: the run completed and its report was written, PASS or a deterministic FAIL (HF-057). The digests
    of the manifest, sidecar and report bind the completion to those bytes."""
    manifest = json.loads(Path(manifest_path).read_text())
    aedt = manifest.get("aedt") if isinstance(manifest.get("aedt"), Mapping) else {}
    sidecar = Path(manifest_path).parent / dataset_record_name(task.cfg.project.dataset_id,
                                                               task.cfg.solver.frequency_ghz)
    return {"solve_completed": True, "acceptance_passed": bool(passed),
            "manifest_sha256": sha256_file(manifest_path), "sidecar_sha256": sha256_file(sidecar),
            "report_sha256": sha256_file(report), "report": str(report), "plan_sha256": task.plan_sha256,
            "index": task.index, "aedt": {"pid": aedt.get("pid"), "port": aedt.get("port")},
            "finished_utc": _utc_now()}


def guard_failure_line(task: TaskContext, exc: licence_guard.GuardError) -> str:
    """The last log line of a run whose licence guard stopped it inside ``run_job``, before AEDT started (OR-045).
    Only ``licence_guard.LeaseRefused``, ``acquire_lease``'s refusal for want of capacity, is called a refusal; in an
    array, a refusal because every slot of the reservation is held says that an earlier task's held lease, its
    cleanup unverified, makes it expected (HF-058(2)). Any other guard failure (the lock, a record, the launch scope)
    is a fault, named neutrally."""
    if not isinstance(exc, licence_guard.LeaseRefused):
        return f"job failed: the licence guard failed before AEDT started: {exc}; nothing was solved"
    root = task.guard.get("root")
    line = f"job failed: launch lease refused by the licence guard (OR-045), so nothing was solved: {exc}."
    if exc.reason == "slots" and task.array_job_id:
        return (f"{line} Under the array's reservation {task.guard.get('reservation')}, a launch lease an earlier task "
                f"still holds, its AEDT cleanup not yet verified, keeps its slot (HF-058(2)), so this refusal is "
                f"expected while it is held: list the job's leases with python -m bbsim.licence_guard --root {root} "
                f"status --job {task.array_job_id}, release a held one only after scope-check on its host (release "
                f"LEASE --confirm-cleanup REASON), then rerun task {task.index}")
    return (f"{line} python -m bbsim.licence_guard --root {root} status lists the launch leases holding the "
            f"capacity; rerun task {task.index} once one is released after its cleanup is verified")


def _main_plan(args: argparse.Namespace, cleanup: ExitStack, argv: Sequence[str]) -> int:
    try:
        task = plan_preflight(args.plan, args.plan_sha256, args.plan_index, os.environ)
        dirs = create_job_dirs(task.cfg.output.root, task.cfg.project.dataset_id, task.cfg.solver.frequency_ghz,
                               task.job_id)
    except (OSError, ValueError, ImportError, licence_guard.GuardError, EnvironmentStateError) as exc:
        print(f"refused before the job started: {exc}", file=sys.stderr)
        return 2
    _ending.job_root, _ending.index = dirs.root, task.index
    cleanup.callback(_setup_logging(dirs.logs / "run.log", args.log_level))
    _write_json_atomic(dirs.root / START_NAME, start_record(task, dirs, argv, os.environ))
    write_json(dirs.root / "effective_config.json", config_to_dict(task.cfg))
    log.info("job %s -> %s: task %d (%s, class %s) of plan %s (sha256 %s), %s policy, schema %d", task.job_id,
             dirs.root, task.index, task.task.get("label"), task.task.get("class"), task.plan_path, task.plan_sha256,
             task.policy, task.cfg.output.schema)
    log.info(_guard_log_line(task.guard))
    log.info(_environment_log_line(task.state))
    if task.reference is not None:
        log.info("column-order reference from the plan's copy (%s, %s)", task.reference.get("source_job"),
                 task.reference.get("aedt_version"))
    for warning in task.warnings:
        log.warning(warning)
    try:
        manifest = Path(run_job(task.cfg, dirs, task.job_id, reference=task.reference,
                                aedt_temp=task.aedt_temp, launch_timeout_s=task.launch_timeout_s,
                                environment=task.state, expected_lattice=task.expected_lattice,
                                plan_record=task.plan_record))
    except SystemExit as exc:
        _log_system_exit("job", exc)
        raise
    except licence_guard.LockWindowClosed as exc:
        if stop.current() is None:
            log.error(guard_failure_line(task, exc))
            return 1
        # Under a stop the guard's closed lock window is the stop's, never a guard refusal (HF-059).
        log.warning("stop: the licence guard's lock window closed under the stop (%s)", exc)
        stop.raise_stop()
    except licence_guard.GuardError as exc:
        log.error(guard_failure_line(task, exc))
        return 1
    except Exception:  # noqa: BLE001 - report and exit non-zero; the session is already released
        log.exception("job failed")
        return 1
    return _judge(task, dirs, manifest)


def _judge(task: TaskContext, dirs: JobDirs, manifest: Path) -> int:
    """The array_run check of a completed run against its plan (``bbsim.run_acceptance``), its rows logged and its
    report written, then ``done.json`` and the run's last log line. A check that does not finish, or a report that
    cannot be written, leaves no ``done.json``: the task is incomplete, never a verdict (HF-057). A passing check opens
    the run's way-out window before ``done.json`` is written, so a stop after it keeps the pass (HF-059)."""
    from bbsim import run_acceptance

    try:
        result = run_acceptance.check(dirs.root, task.plan_path, task.plan_sha256, task.index, write=False)
        for line in result.format_rows().splitlines():
            log.info("%s", line)
        run_acceptance.write_report(result)
        for line in result.format_footer().splitlines():
            if line:
                log.info("%s", line)
    except SystemExit as exc:
        _log_system_exit("the array_run check", exc)
        raise
    except Exception:  # noqa: BLE001 - an incomplete task, rerun; the solved project stays in the job
        log.exception("job failed: the solve and export completed but the array_run check did not finish, so there "
                      "is no report and no %s; the solved project %s is kept", DONE_NAME, dirs.project)
        return 1
    if result.report is None:
        log.error("job failed: the solve and export completed but the array_run report was not written (%s), so "
                  "there is no %s", result.report_error, DONE_NAME)
        return 1
    evidence_durable = False
    if result.passed:
        # A passed task's checkpoint is deleted only once its pass is durable (OR-058): the evidence the check named is
        # fsynced before done.json is written. A failed sync only keeps the checkpoint; the verdict is unchanged.
        evidence_durable = _sync_pass_evidence(task, dirs, manifest, Path(result.report))
        # A passing task's way out begins before its done.json is written (HF-059): from here a first stop is recorded
        # in stopped.json and never raised, so the exit 0 and the PASS line stand beside the passing done.json. A
        # failing done.json opens no window, and nothing later closes this one.
        stop.begin_way_out()
    try:
        _write_json_atomic(dirs.root / DONE_NAME, done_record(task, manifest, Path(result.report), result.passed))
    except (OSError, ValueError) as exc:
        log.error("job failed: %s could not be written (%s); the report %s stands", DONE_NAME, exc, result.report)
        return 1
    if result.passed:
        if evidence_durable:
            _delete_checkpoint_after_pass(dirs)
        log.info("done; manifest at %s", manifest)
        return 0
    log.error("completed; acceptance FAIL (%s); manifest at %s", ", ".join(c.name for c in result.failures) or
              "the report", manifest)
    return 1


def _sync_pass_evidence(task: TaskContext, dirs: JobDirs, manifest: Path, report: Path) -> bool:
    """For a passed array task with a checkpoint, fsync the evidence its check named, the ``array_run`` report, the
    manifest and the sidecar (their writers replace files without an fsync), then their directory, before
    ``done.json`` is written (OR-058). True when they are durable; False with no checkpoint (nothing is synced or
    logged) or when a sync failed (logged; the checkpoint and its seal are kept). Never raises an Exception."""
    try:
        if not solve_record.checkpoint_present(dirs.root):
            return False
        sidecar = manifest.parent / dataset_record_name(task.cfg.project.dataset_id, task.cfg.solver.frequency_ghz)
        solve_record.sync_files([report, manifest, sidecar])
        return True
    except Exception as exc:  # noqa: BLE001 - a failed sync only keeps the checkpoint (OR-058)
        log.error("the pass evidence could not be synced before %s was written (%s); %s and %s are kept", DONE_NAME,
                  exc, dirs.root / solve_record.CHECKPOINT_DIR, dirs.root / solve_record.SEAL_NAME)
        return False


def _delete_checkpoint_after_pass(dirs: JobDirs) -> None:
    """A passed array task's checkpoint, deleted (OR-058, OR-055), once ``_sync_pass_evidence`` made its evidence
    durable and the passing ``done.json`` is written. Runs inside the way out ``_judge`` opened before that write, and
    changes no verdict: ``_judge`` returns 0 whatever happens here.

    ``done.json`` is fsynced, then its directory. A failed sync, or a stop already recorded (in a session's way out,
    or since this window opened), keeps the checkpoint and its seal. Then the stage is marked and
    ``solve_record.delete_checkpoint`` removes the seal, then the copy; a stop or a failure there is logged by it with
    what it left. The run's session has exited by now: no AEDT session or launch lease is started, and any unresolved
    launch lease stays held (HF-058(2))."""
    checkpoint, seal = dirs.root / solve_record.CHECKPOINT_DIR, dirs.root / solve_record.SEAL_NAME
    try:
        if (current := stop.current()) is not None:
            log.warning("stop: %s was recorded before the checkpoint's delete; %s and %s are kept", current.signal,
                        checkpoint, seal)
            return
        try:
            solve_record.sync_files([dirs.root / DONE_NAME])
        except OSError as exc:
            log.error("%s could not be synced before the checkpoint's delete (%s); %s and %s are kept", DONE_NAME,
                      exc, checkpoint, seal)
            return
        if (current := stop.current()) is not None:
            log.warning("stop: %s was recorded before the checkpoint's delete; %s and %s are kept", current.signal,
                        checkpoint, seal)
            return
        stop.mark_stage(solve_record.DELETE_STAGE)
        solve_record.delete_checkpoint(dirs.root)
    except Exception:  # noqa: BLE001 - a failed delete changes no verdict (OR-058); the leftover is named
        log.exception("the checkpoint's delete failed; %s and %s may be left in place, and the task stays passed",
                      checkpoint, seal)


def _log_system_exit(what: str, exc: SystemExit) -> None:
    signal_name = {stop.EXIT_TERM: " from SIGTERM", stop.EXIT_USR1: " from SIGUSR1"}.get(exc.code, "")
    log.error("%s stopped by SystemExit(%s)%s; what the way out did (the session's release or the stop of its launch "
              "scope, the launch lease, AEDT's temp directory) is logged above", what, exc.code, signal_name)


class _Ending:
    """What ``main`` needs at the run's end for ``stopped.json`` and plan mode's RESULT line, set as the run learns it:
    plan mode or not, the job directory, the plan task's index, the session's AEDT temp record (HF-059), and the
    run's published solve record (OR-058)."""

    def __init__(self, plan: bool = False) -> None:
        self.plan = plan
        self.job_root: Path | None = None
        self.index: int | None = None
        self.aedt_temp: Mapping | None = None
        self.solve_record: dict | None = None       # {path, sha256} once solved.json is published (OR-058)


_ending = _Ending()


def _stage_text(current: stop.Stop) -> str:
    """The stop's stage as the records name it: a way-out stop names whose way out it was (``way out after solve``);
    ``none`` before any stage was marked."""
    if current.stage == stop.WAY_OUT_STAGE and current.interrupted_stage:
        return f"{current.stage} after {current.interrupted_stage}"
    return current.stage or "none"


def stop_record(current: stop.Stop, aedt_temp: Mapping | None, exit_code: int) -> dict:
    """``stopped.json``, and ``run_modes``' manifest ``stop`` (HF-059): the stop's first signal and time, every
    delivery, the stage it came in and the stage it interrupted, the launch lease and its outcome as the stop's report
    gives them (null when no report exists: a signal before the lease was held), the rest of that report as evidence,
    the seconds from the stop's arrival as dated (``Stop.monotonic``, HF-059) to this record, the task-mode restore the
    stop skipped (null when none was skipped, as in off mode; its ``cfg`` is the config glob), and the run's exit
    code."""
    report = dict(current.report) if current.report is not None else None
    lease = report.pop("lease", None) if report is not None else None
    outcome = report.pop("outcome", None) if report is not None else None
    used = None if current.monotonic is None else round(time.monotonic() - current.monotonic, 3)
    return {"signal": current.signal, "utc": current.utc, "deliveries": list(current.deliveries),
            "stage": current.stage, "interrupted_stage": current.interrupted_stage, "lease": lease,
            "outcome": outcome, "evidence": report, "seconds_used": used,
            "aedt_temp_restore_skipped": None if aedt_temp is None else aedt_temp.get("restore_skipped"),
            "exit_code": exit_code}


def _record_stop(final: int) -> None:
    """Under a recorded stop, whatever the ending, write ``<job>/stopped.json`` and log the run's last line about it.
    A stop before the job directory exists has nowhere to be recorded but the log (nothing was started)."""
    current = stop.current()
    if current is None:
        return
    record = stop_record(current, _ending.aedt_temp, final)
    record["solve_record"] = None if _ending.solve_record is None else dict(_ending.solve_record)
    path = None if _ending.job_root is None else Path(_ending.job_root) / STOPPED_NAME
    if path is not None:
        try:
            _write_json_atomic(path, record)
        except (OSError, TypeError, ValueError) as exc:
            log.error("stop: %s could not be written: %s", path, exc)
            path = None
    ended_by_stop = final == stop.exit_code()
    (log.error if ended_by_stop else log.warning)(
        "stop: %s in stage %s; launch lease %s %s; exit %d%s; recorded in %s", current.signal, _stage_text(current),
        record["lease"] or "none", record["outcome"] or "none", final,
        "" if ended_by_stop else " (the run's own: the stop came in its way out)",
        path if path is not None else "the log only")


def result_line(final: int) -> str:
    """Plan mode's last stdout line, the array script's former last line (HF-059): the script execs the runner."""
    index = _ending.index if _ending.index is not None else (os.environ.get("SLURM_ARRAY_TASK_ID") or "?")
    current = stop.current()
    if final == 0:
        return "== RESULT: PASS"
    if current is not None and final == stop.exit_code():
        outcome = (current.report or {}).get("outcome") or "none"
        return (f"== RESULT: FAIL stopped by {current.signal} in stage {_stage_text(current)} (exit {final}; lease "
                f"{outcome})")
    if final == 2:
        return f"== RESULT: FAIL the runner refused task {index} before AEDT (exited 2)"
    return (f"== RESULT: FAIL the runner exited {final} on task {index} (its job's done.json, run.log and "
            f"array_run.json say why)")


def _dispatch(argv: list[str], cleanup: ExitStack) -> int:
    args = parse_args(argv)
    if args.plan is not None:
        return _main_plan(args, cleanup, argv)
    if args.from_solved is not None:
        return _main_from_solved(args, cleanup)
    return _main_config(args, cleanup)


def main(argv: list[str] | None = None) -> int:
    """The CLI. For the length of the run TERM and USR1 go through ``bbsim.stop`` (HF-059); a recorded stop is
    reset first, so ``main`` can run twice in one process. Under a stop, however the run ends, ``stopped.json`` is
    written and the log's last line names it; the exit is ``stop.ending_code``'s, so a stop swallowed into a return
    still ends with its code, and a stop that came only in the way out of a finished run leaves the run's own. Plan
    mode prints its RESULT line on stdout, last. The run's log handlers are removed and closed on the way out
    (HF-057)."""
    global _ending
    args = list(sys.argv[1:] if argv is None else argv)
    stop.reset()
    _ending = _Ending(plan=any(a == "--plan" or a.startswith("--plan=") for a in args))
    restore = stop.install()
    raised: SystemExit | None = None
    error: Exception | None = None
    try:
        with ExitStack() as cleanup:
            try:
                code: Any = _dispatch(args, cleanup)
            except SystemExit as exc:
                code, raised = exc.code, exc
            except Exception as exc:  # noqa: BLE001 - plan mode reports it in its RESULT line; otherwise raised again
                if _ending.plan:
                    log.exception("the runner failed")
                else:
                    error = exc
                code = 1
            # From here on a first signal is recorded, never raised: the run's own ending stands, and is recorded.
            stop.begin_way_out()
            final = stop.ending_code(code)
            _record_stop(final)
        if _ending.plan:
            print(result_line(final), flush=True)
    finally:
        restore()
    if error is not None:
        raise error
    if raised is not None:
        own = 0 if raised.code is None else raised.code if isinstance(raised.code, int) else 1
        if final != own:
            raise SystemExit(final) from raised
        raise raised
    return final


def _main_config(args: argparse.Namespace, cleanup: ExitStack) -> int:
    if args.config is None:
        print("refused: one of --config or --from-solved is required", file=sys.stderr)
        return 2
    cfg = load_config(args.config, overrides_from_args(args))
    if not cfg.project.path.is_file():
        print(f"prepared project not found: {cfg.project.path} (run prepare_hfss_project.py first, or pass --project)",
              file=sys.stderr)
        return 2
    reference = None
    try:
        if args.column_order_reference is not None:
            if cfg.output.schema != 2:
                raise ValueError(f"--column-order-reference applies to schema 2 only; {args.config} writes schema "
                                 f"{cfg.output.schema}")
            reference = load_reference(args.column_order_reference)
        check_before_aedt(cfg, reference)
        guard = check_guard_before_job()
        environment = environment_state(REPO_ROOT)
    except (OSError, ValueError, ImportError, licence_guard.GuardError, EnvironmentStateError) as exc:
        print(f"refused before the job started: {exc}", file=sys.stderr)
        return 2
    job_id = args.job_id or default_job_id()
    dirs = create_job_dirs(cfg.output.root, cfg.project.dataset_id, cfg.solver.frequency_ghz, job_id)
    _ending.job_root = dirs.root
    cleanup.callback(_setup_logging(dirs.logs / "run.log", args.log_level))
    write_json(dirs.root / "effective_config.json", config_to_dict(cfg))
    log.info("job %s -> %s (schema %d)", job_id, dirs.root, cfg.output.schema)
    log.info(_guard_log_line(guard))
    (log.warning if environment.dirty else log.info)(_environment_log_line(environment))
    if reference is not None:
        log.info("column-order reference from %s (%s, %s)", args.column_order_reference, reference.get("source_job"),
                 reference.get("aedt_version"))
    warning = allocation_warning(cfg.solver.cores)
    if warning:
        log.warning(warning)
    return _run_logged("job", functools.partial(
        run_job, cfg, dirs, job_id, reference=reference, aedt_temp=args.temp_settings,
        launch_timeout_s=args.launch_timeout_s, environment=environment))


if __name__ == "__main__":
    raise SystemExit(main())
