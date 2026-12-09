"""Guarded submission of a job-array plan's jobs (HF-057, OR-044, OR-045): every array, rerun, licence monitor and
assembly job of a plan goes through ``licence_guard.Guard.submit``, its script the plan's recorded bridge blob given to
sbatch on stdin. Nothing here calls sbatch or scontrol directly.

``submit(plan, sha256, what, ...)`` checks everything before anything is reserved; each refusal is one ``SubmitError``
line (exit 2):

- the plan file's bytes have the given sha256 and schema ``bbsim-array-plan/2``, and it is its ``run_dir``'s
  ``plan.json``;
- the guard is the shared one and the plan's: ``Guard.root`` is ``licence_guard.DEFAULT_ROOT``
  (``array_plan.check_shared_guard``; every task refuses another guard at its preflight, OR-045) and the plan's
  ``guard_dir``, and an inherited ``BBSIM_LICENCE_GUARD`` names the same directory (the guard checks both again; a
  second guard cannot bypass the cap);
- the plan's worktree ``<RUN>/code`` is clean at the plan's commit (``manifest.environment_state``, one seam);
- the plan's bridge is its code checkout's sibling clone ``../bbridge`` (OR-044), checked before anything is captured;
- an array: its class and indices are the plan's (a rerun's indices lie in one class, and a class already submitted is
  submitted again only as a rerun), its resources are well formed, the installed PyAEDT is the plan's, every pending or
  running ``bbsim:`` array runs at the plan's cores (the planner's rule, repeated before every array submission,
  HF-057; it runs outside the guard lock, so two submissions started at the same instant from separate shells can
  both pass it, and plans at different cores are submitted one after another), a production plan's frozen HF-041
  column-order reference still has its recorded sha256 and still fits the worktree's exporter files and the installed
  PyAEDT (``dataset_v2.check_reference_before_aedt``), and a probe plan records none;
  a monitor: the plan runs one, and an array of the plan is in ``submissions.log`` for it to watch;
- a first submission (a class's array, not a rerun; the monitor; the assembly): no reservation of the plan's in the
  guard (``Guard._read_reservations``) that is pending, uncertain or bound, or released with a job id, lacks its
  ``submissions.log`` line (``_unaccounted``): such a job was or may have been submitted, and the refusal names
  ``reconcile --resolve`` when its job is unknown, else the planner's ``--log-submission`` line. ``remaining`` prints
  no block while one exists, only those lines. A rerun is not in that check (``_unaccounted`` leaves reruns out; a
  class's indices may be rerun any number of times): an uncertain rerun is settled by the guard itself, whose
  admission refuses every submission that holds a slot while an uncertain reservation holds slots (a rerun holds at
  least one, so a second paste of the same rerun is refused too), until ``reconcile --resolve`` settles it;
- the plan's own sbatch arguments pass ``licence_guard.check_user_sbatch_args`` and set none of the resources the plan
  sets itself (``PLAN_RESOURCE_OPTIONS``); a dependency is ``after[any|ok|notok]:JOBID[:JOBID...]``;
- the script is the git blob of the recorded bridge commit with the recorded sha256 (``capture_script``): a commit or
  a blob that is no longer there, or other bytes, refuses naming the commit, and the live file is never read;
- a re-extraction (``rerun --indices I,J --reextract I=RECORD@SHA256 ...``, one ``--reextract`` per index; OR-058):
  the captured array script holds the line ``array_plan.ARRAY_MODES_LINE``, without which it would run a full solve;
  each record is a ``solved.json`` whose bytes have the given sha256 and fit the plan task
  (``solve_record.record_problems``), and its job is a sealed source in its task's folder under the plan's jobs root
  whose start.json names this plan and task and whose launch lease is released (``solve_record.source_problems``).
  The source's working ``project/`` is never read. As a rerun it is not refused for a class already submitted, is not
  in ``_unaccounted``, takes the stop's margin on ``--time`` and is admitted at the plan's cores with its throttle,
  like any rerun (HF-057).

Then ``Guard.submit`` reserves (an array its class throttle, at most its task count; a monitor or an assembly no slot),
repeats admission under its lock and runs ``sbatch --parsable --export=ALL`` with the captured bytes on stdin and:
``--job-name`` (``bbsim_<name>``, with ``_mon`` or ``_asm`` for the monitor and the assembly), ``--comment`` (the plan's
``slurm.comment``, ``bbsim:<RUN>/plan.json``, which marks every job of the plan as managed),
``--array=INDICES%THROTTLE`` (arrays), ``--chdir=<RUN>/code``, ``--output`` under ``<RUN>/slurm``, the resources,
``--dependency`` with ``--kill-on-invalid-dep=yes`` when one is given, and for arrays the plan's own sbatch arguments.
No script path, plan path or context is in argv: the job gets its context in sbatch's environment, which
``--export=ALL`` passes on, ``BBSIM_CODE_DIR`` (``<RUN>/code``) and ``BBSIM_JOB`` (``encode_job``), beside the
guard's ``BBSIM_LICENCE_GUARD`` and ``BBSIM_GUARD_RESERVATION``. Each admitted submission appends one JSON line to
``<RUN>/submissions.log``: {kind, class, id, utc, script, script_sha256, bridge_commit, reservation, admitted (true),
plan_sha256, indices, rerun, dependency}, and a re-extraction's ``reextract`` map besides.
``log_submission`` (the planner's ``--log-submission RUN KIND ID``) records a job submitted by hand with
``admitted: false``; it reserves nothing and grants no admission.

``BBSIM_JOB`` is unpadded base64url of compact UTF-8 JSON holding exactly ``JOB_KEYS``, so it matches
``^[A-Za-z0-9_-]+$`` and holds no ``=``, ``,``, space or quote whatever the values; ``plan`` and ``plan_sha256`` are
never null. A re-extraction's context alone is versioned: ``JOB_KEYS`` plus ``schema`` (``JOB_SCHEMA``,
``bbsim-array-job/2``) and ``reextract``, {index: {record, sha256, checkpoint_sha256}} for exactly its indices, the
last the sha256 of the source's seal as read at submission. Every other submission keeps the legacy payload byte for
byte; code that predates the map refuses the versioned payload rather than solve (OR-058). The guard's reservation
context and the ``submissions.log`` line carry the same map; ``admitted_context`` reads a reservation's context back.
A job reads one value with ``python -m bbsim.array_submit job-field NAME`` (``job_field``), run from
``BBSIM_CODE_DIR``: it checks the plan's bytes against the context's sha256, ``BBSIM_CODE_DIR`` (the plan's worktree,
the checkout this module was imported from, clean at the plan's commit), ``BBSIM_LICENCE_GUARD`` (the shared guard,
the context's and the plan's ``guard_dir``) and the context against the plan, and refuses a value holding a newline,
carriage return or NUL; a list prints one element per line (nothing for an empty list; an empty element is
refused), null an empty line. ``job-field reextract_record`` and ``job-field reextract_sha256`` print this task's
(``SLURM_ARRAY_TASK_ID``) record and its sha256 from a re-extraction's map, an empty line when the context holds none,
and refuse a map without this task.

The assembly alone takes the assembler's ``--choose [PLAN_SHA256:]INDEX=JOB``, ``--allow-unqualified
[PLAN_SHA256:]INDEX`` and ``--tree PATH`` (``assembly_args``; HF-057, OR-027), which reach its job as the context's
``extra_args``: each is checked before anything is reserved, by the assembler's own parser and its reading of these
choices against the plan (``assemble.parse_choices``), with absolute paths, no empty value and no control character
(``--tree`` not for a probe plan, which assembles no tree). ``job-field extra_args`` prints them one argument per
line, each line ending in a newline, and nothing at all for none, so a bash script passes them on without ``eval``,
under ``set -u`` too (``${ARGS[@]+...}`` expands an empty array to no word on bash 3.2, where a bare ``"${ARGS[@]}"``
is an unbound variable, and on 4.4 and later)::

    EXTRA=$(python -m bbsim.array_submit job-field extra_args) || exit 2
    ARGS=()
    if [ -n "$EXTRA" ]; then while IFS= read -r a; do ARGS+=("$a"); done <<< "$EXTRA"; fi
    python assemble_hfss_dataset.py --plan "$PLAN" --plan-sha256 "$SHA256" ${ARGS[@]+"${ARGS[@]}"}

CLI (``--root`` names the shared guard, ``licence_guard.DEFAULT_ROOT``, its default and the only root it takes, for
every command: OR-045): ``submit PLAN SHA256
{array,monitor,assembly} [--class NAME] [--dependency DEP] [--choose C]... [--allow-unqualified A]... [--tree T]``
(the last three the assembly's), full option names only; ``rerun PLAN SHA256 --indices I,J [--mem M] [--time T]
[--qos Q] [--reextract I=RECORD@SHA256]...``, nothing else; ``throttle PLAN SHA256 ARRAY_ID THROTTLE``, a live
throttle change of an array of this plan through ``Guard.change_throttle``, the only throttle change
``submissions.log`` records (``python -m bbsim.licence_guard throttle`` changes it without a line there); ``remaining
PLAN SHA256``, what remains of the plan's printed block after some of its jobs are in ``submissions.log``
(``remaining_block``), its ids already admitted written out, ready to paste, which every STOP of the block prints;
``job-field NAME``. ``submit`` and ``rerun`` print the job id alone on stdout. Exit codes: 2 refused before anything
was reserved or submitted, 1 failed, 0 success. I1's probe and lock test are submitted by path through the guard and
use none of this. Standard library at import; ``dataset_v2`` (numpy, pandas) only for a production array's reference
check, and the planner's config and the record checks (numpy) only for a re-extraction.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Any

from bbsim import array_plan, licence_guard, solve_record
from bbsim.manifest import GIT_TIMEOUT_S, REPO_ROOT, EnvironmentState, EnvironmentStateError, environment_state

CODE_DIR_ENV = "BBSIM_CODE_DIR"
JOB_ENV = "BBSIM_JOB"
JOB_KEYS = ("plan", "plan_sha256", "kind", "class", "script", "script_sha256", "bridge_commit", "extra_args",
            "code_commit", "guard_dir")
# A re-extraction's job context is versioned: JOB_KEYS plus these two, its schema JOB_SCHEMA and its map of each
# submitted index to {record, sha256, checkpoint_sha256} (OR-058). Every other context keeps exactly JOB_KEYS, which
# code before the map reads; that code refuses the versioned one rather than run it as a solve.
VERSIONED_KEYS = ("schema", "reextract")
JOB_SCHEMA = "bbsim-array-job/2"
REEXTRACT_ENTRY_KEYS = ("record", "sha256", "checkpoint_sha256")
REEXTRACT_FIELDS = ("reextract_record", "reextract_sha256")      # job-field's names for this task's map entry
JOB_FIELDS = JOB_KEYS + REEXTRACT_FIELDS
WHATS = ("array", "monitor", "assembly")
SCRIPTS = {"array": array_plan.ARRAY_SCRIPT, "monitor": array_plan.MONITOR_SCRIPT,
           "assembly": array_plan.ASSEMBLY_SCRIPT}
JOB_NAME_SUFFIX = {"array": "", "monitor": "_mon", "assembly": "_asm"}
SUBMISSIONS_LOG = "submissions.log"
MONITOR_MEM = "1G"
# The resources the plan sets on every job itself; a plan's own sbatch arguments may not set them a second time.
PLAN_RESOURCE_OPTIONS = ("--cpus-per-task", "--mem", "--time", "--qos")

_HEX64 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_JOB_TEXT = re.compile(r"[A-Za-z0-9_-]+")
_JOB_ID = re.compile(r"[0-9]+")
_DEPENDENCY = re.compile(r"(?:after|afterany|afterok|afternotok)(?::[0-9]+(?:_[0-9]+)?)+")
_JOB_NAME = re.compile(r"bbsim_[A-Za-z0-9][A-Za-z0-9._-]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_INDEX = re.compile(r"0|[1-9][0-9]*")


class SubmitError(RuntimeError):
    """Refused before anything was reserved or submitted (exit 2); the message names what and why."""


class SubmissionNotLogged(RuntimeError):
    """The job was submitted and its reservation bound, but its ``submissions.log`` line could not be written
    (exit 1)."""


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """git in ``repo`` with no ``GIT_*`` variable of the caller's (``GIT_DIR`` would name another repository)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    command = ["git", "--no-optional-locks", "-C", str(repo), *args]
    try:
        return subprocess.run(command, capture_output=True, timeout=GIT_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        raise SubmitError(f"{' '.join(command)} timed out after {GIT_TIMEOUT_S} s") from None
    except OSError as exc:
        raise SubmitError(f"git could not run on {repo}: {exc}") from None


def _git_error(run: subprocess.CompletedProcess) -> str:
    return _one_line(run.stderr.decode(errors="replace"))


# --- the script: the recorded bridge blob ---------------------------------------------------------------------------

def capture_script(bridge_repo: Path, commit: str, relpath: str, sha256: str) -> bytes:
    """The bytes of ``relpath`` at ``commit`` in the bridge clone, read as a git blob, never from the working tree, and
    required to have the sha256 the plan recorded (OR-044). A commit or blob the clone no longer holds (a
    force-push, a gc, a re-clone) or other bytes raise ``SubmitError`` naming the commit: the plan's scripts are
    submitted from that commit only."""
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise SubmitError(f"the recorded bridge commit {commit!r} is not a full commit id")
    if not isinstance(relpath, str) or not relpath or relpath.startswith(("/", "-")) or "\\" in relpath \
            or _CONTROL.search(relpath) or any(part in ("", ".", "..") for part in relpath.split("/")):
        raise SubmitError(f"the bridge script {relpath!r} is not a path inside the bridge clone")
    if not isinstance(sha256, str) or not _HEX64.fullmatch(sha256):
        raise SubmitError(f"the recorded sha256 of {relpath} is {sha256!r}, not a sha256")
    repo = Path(bridge_repo)
    if _git(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
        raise SubmitError(f"the recorded bridge commit {commit} is not in the bridge clone {repo}: it is no longer "
                          "reachable there (a force-push, a gc or a re-clone). A plan's scripts are submitted from its "
                          "commit only, never from the live files; nothing is submitted. Restore the commit in the "
                          "clone, or plan again")
    run = _git(repo, "cat-file", "blob", f"{commit}:{relpath}")
    if run.returncode != 0:
        raise SubmitError(f"the recorded bridge commit {commit} holds no {relpath} in {repo} ({_git_error(run)}); "
                          "nothing is submitted")
    digest = _sha256(run.stdout)
    if digest != sha256:
        raise SubmitError(f"{relpath} at the recorded bridge commit {commit} has sha256 {digest}, not the plan's "
                          f"{sha256}; nothing is submitted")
    return run.stdout


# --- the job's context ----------------------------------------------------------------------------------------------

def _check_reextract(value: Any, where: str) -> dict:
    """A re-extraction map: nonempty, each key a task index in canonical decimal, each entry exactly
    ``REEXTRACT_ENTRY_KEYS``, its record an absolute path to a ``solved.json`` with no control character and its two
    digests sha256s; returned sorted by index (OR-058)."""
    if not isinstance(value, Mapping) or not value:
        raise SubmitError(f"{where} must map each submitted index to its record, got {value!r}")
    checked = {}
    for key, entry in value.items():
        if not isinstance(key, str) or not _INDEX.fullmatch(key):
            raise SubmitError(f"{where} names the index {key!r}, which is not a task index in decimal")
        if not isinstance(entry, Mapping) or set(entry) != set(REEXTRACT_ENTRY_KEYS):
            raise SubmitError(f"{where} for task {key} must hold exactly {', '.join(REEXTRACT_ENTRY_KEYS)}, got "
                              f"{entry!r}")
        record = entry["record"]
        if not isinstance(record, str) or not os.path.isabs(record) or _CONTROL.search(record) \
                or os.path.basename(record) != solve_record.RECEIPT_NAME:
            raise SubmitError(f"{where} for task {key} names the record {record!r}, which is not an absolute path to "
                              f"a {solve_record.RECEIPT_NAME} without control characters")
        for name in ("sha256", "checkpoint_sha256"):
            if not isinstance(entry[name], str) or not _HEX64.fullmatch(entry[name]):
                raise SubmitError(f"{where} for task {key} gives the {name} {entry[name]!r}, which is not a sha256")
        checked[key] = {name: entry[name] for name in REEXTRACT_ENTRY_KEYS}
    return {key: checked[key] for key in sorted(checked, key=int)}


def _check_context(context: Any) -> dict:
    """A job context, exactly ``JOB_KEYS`` (the legacy payload) or, for a re-extraction, ``JOB_KEYS`` plus
    ``VERSIONED_KEYS`` with schema ``JOB_SCHEMA``, an array of a class and its map (OR-058)."""
    if not isinstance(context, Mapping):
        raise SubmitError(f"a job context is an object, got {type(context).__name__}")
    keys = set(context)
    versioned = bool(keys & set(VERSIONED_KEYS))
    if versioned and keys != set(JOB_KEYS + VERSIONED_KEYS):
        expected = set(JOB_KEYS + VERSIONED_KEYS)
        raise SubmitError(f"a versioned job context ({JOB_SCHEMA}) holds exactly "
                          f"{', '.join(JOB_KEYS + VERSIONED_KEYS)}; missing {sorted(expected - keys)}, unexpected "
                          f"{sorted(map(str, keys - expected))}")
    if not versioned and keys != set(JOB_KEYS):
        raise SubmitError(f"a job context holds exactly {', '.join(JOB_KEYS)}; missing "
                          f"{sorted(set(JOB_KEYS) - keys)}, unexpected {sorted(map(str, keys - set(JOB_KEYS)))}")
    for name in ("plan", "guard_dir"):
        value = context[name]
        if not isinstance(value, str) or not os.path.isabs(value):
            raise SubmitError(f"the job context's {name} must be an absolute path, never null, got {value!r}")
    for name in ("plan_sha256", "script_sha256"):
        if not isinstance(context[name], str) or not _HEX64.fullmatch(context[name]):
            raise SubmitError(f"the job context's {name} must be a sha256, never null, got {context[name]!r}")
    for name in ("bridge_commit", "code_commit"):
        if not isinstance(context[name], str) or not _COMMIT.fullmatch(context[name]):
            raise SubmitError(f"the job context's {name} must be a full commit id, got {context[name]!r}")
    if context["kind"] not in WHATS:
        raise SubmitError(f"the job context's kind must be one of {', '.join(WHATS)}, got {context['kind']!r}")
    if context["class"] is not None and not isinstance(context["class"], str):
        raise SubmitError(f"the job context's class must be a name or null, got {context['class']!r}")
    if not isinstance(context["script"], str) or not context["script"]:
        raise SubmitError(f"the job context's script must name the bridge script, got {context['script']!r}")
    extra = context["extra_args"]
    if not isinstance(extra, list) or not all(isinstance(a, str) for a in extra):
        raise SubmitError(f"the job context's extra_args must be a list of strings, got {extra!r}")
    checked = {name: (list(context[name]) if name == "extra_args" else context[name]) for name in JOB_KEYS}
    if versioned:
        if context["schema"] != JOB_SCHEMA:
            raise SubmitError(f"the job context's schema must be {JOB_SCHEMA}, got {context['schema']!r}")
        if context["kind"] != "array" or not isinstance(context["class"], str):
            raise SubmitError(f"only an array of a class re-extracts, but this versioned job context is a "
                              f"{context['kind']} of class {context['class']!r}")
        checked["schema"] = JOB_SCHEMA
        checked["reextract"] = _check_reextract(context["reextract"], "the job context's reextract")
    return checked


def encode_job(context: Mapping) -> str:
    """``context`` (exactly ``JOB_KEYS``, or a re-extraction's ``JOB_KEYS`` plus ``VERSIONED_KEYS``) as unpadded
    base64url of compact UTF-8 JSON: only ``[A-Za-z0-9_-]``, so the value travels in the environment unchanged and no
    shell, ``--export`` list or comma can split it."""
    data = json.dumps(_check_context(context), separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return base64.urlsafe_b64encode(data.encode("utf-8")).rstrip(b"=").decode("ascii")


def decode_job(text: str) -> dict:
    """The context ``encode_job`` made: only the unpadded base64url alphabet, the canonical encoding of UTF-8 JSON with
    exactly ``JOB_KEYS`` or a re-extraction's versioned keys (``_check_context``); anything else raises
    ``SubmitError``."""
    if not isinstance(text, str) or not _JOB_TEXT.fullmatch(text):
        shown = text[:40] + "..." if isinstance(text, str) and len(text) > 40 else text
        raise SubmitError(f"{JOB_ENV} must be unpadded base64url, [A-Za-z0-9_-] only, got {shown!r}")
    if len(text) % 4 == 1:
        raise SubmitError(f"{JOB_ENV} has a length no base64 text has ({len(text)})")
    try:
        data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise SubmitError(f"{JOB_ENV} is not base64url: {exc}") from None
    if base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii") != text:
        raise SubmitError(f"{JOB_ENV} is not the canonical encoding of its bytes")
    try:
        context = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SubmitError(f"{JOB_ENV} does not hold UTF-8 JSON: {exc}") from None
    return _check_context(context)


def admitted_context(stored: Any) -> tuple[dict, dict | None]:
    """The job context and the re-extraction map (None when there is none) of a reservation the guard admitted for
    this module: ``stored`` is the reservation's ``context``, the job context ``submit`` encoded plus ``source``,
    ``indices``, ``rerun`` and ``dependency``, and whatever the guard adds (its licence headroom reading), which is
    left out. A legacy exact-key context reads as itself; a map must belong to a rerun and name exactly its indices
    (OR-058). ``SubmitError`` otherwise."""
    if not isinstance(stored, Mapping) or stored.get("source") != "bbsim.array_submit":
        raise SubmitError("the reservation's context was not stored by python -m bbsim.array_submit")
    missing = [name for name in ("indices", "rerun", "dependency") if name not in stored]
    if missing:
        raise SubmitError(f"the reservation's context lacks {', '.join(missing)}")
    names = JOB_KEYS + (VERSIONED_KEYS if any(name in stored for name in VERSIONED_KEYS) else ())
    context = _check_context({name: stored[name] for name in names if name in stored})
    reextract = context.get("reextract")
    if reextract is not None:
        indices = stored["indices"]
        if stored["rerun"] is not True:
            raise SubmitError("the reservation's context holds a re-extraction map, but not as a rerun")
        if not isinstance(indices, list) or not all(type(i) is int for i in indices) \
                or set(reextract) != {str(i) for i in indices}:
            raise SubmitError(f"the reservation's re-extraction map names tasks {', '.join(reextract)}, not its "
                              f"indices {indices!r}")
    return context, reextract


# --- the plan --------------------------------------------------------------------------------------------------------

def read_plan(plan_path: Path | str, plan_sha256: str) -> tuple[Path, dict]:
    """The plan at ``plan_path`` (resolved), whose bytes must have ``plan_sha256``, parsed from those same bytes."""
    if not isinstance(plan_sha256, str) or not _HEX64.fullmatch(plan_sha256):
        raise SubmitError(f"the plan's sha256 must be 64 lowercase hex digits, got {plan_sha256!r}")
    try:
        path = Path(os.fspath(plan_path)).resolve(strict=True)
        data = path.read_bytes()
    except (OSError, RuntimeError, TypeError) as exc:
        raise SubmitError(f"the plan {plan_path} cannot be read ({exc})") from None
    digest = _sha256(data)
    if digest != plan_sha256:
        raise SubmitError(f"the plan {path} has sha256 {digest}, not the given {plan_sha256}: it is not the plan that "
                          "was frozen")
    try:
        plan = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SubmitError(f"the plan {path} is not JSON ({exc})") from None
    if not isinstance(plan, dict) or plan.get("schema") != array_plan.PLAN_SCHEMA:
        raise SubmitError(f"the plan {path} is not a {array_plan.PLAN_SCHEMA} plan")
    run_dir = plan.get("run_dir")
    if not isinstance(run_dir, str) or not os.path.isabs(run_dir) or Path(run_dir).resolve() / "plan.json" != path:
        raise SubmitError(f"the plan {path} is not its run directory's plan.json (run_dir {run_dir!r})")
    return path, plan


def _get(plan: Mapping, *keys: str) -> Any:
    value: Any = plan
    for key in keys:
        if not isinstance(value, Mapping) or key not in value:
            raise SubmitError(f"the plan records no {'.'.join(keys)}")
        value = value[key]
    return value


def _check_root(plan: Mapping, guard: Any) -> Path:
    """The guard's root, which must be the plan's ``guard_dir`` and any inherited ``BBSIM_LICENCE_GUARD``'s."""
    root = getattr(guard, "root", None)
    if not isinstance(root, Path):
        raise SubmitError(f"submit takes a licence_guard.Guard, got {type(guard).__name__}")
    _plan_check(array_plan.check_shared_guard, root, "the guard's root")
    recorded = _get(plan, "guard_dir")
    if not isinstance(recorded, str) or Path(recorded).resolve() != root:
        raise SubmitError(f"the plan's guard_dir {recorded!r} is not this guard {root}; one guard holds the shared cap "
                          "(OR-045)")
    inherited = os.environ.get(licence_guard.GUARD_ENV)
    if inherited and Path(inherited).resolve() != root:
        raise SubmitError(f"the inherited {licence_guard.GUARD_ENV}={inherited} names another guard than {root}; one "
                          "guard holds the shared cap (OR-045)")
    return root


def _check_code(plan: Mapping, env: EnvironmentState | None) -> EnvironmentState:
    """The plan's worktree, clean at the plan's commit; ``env`` is its ``manifest.environment_state`` (tests inject
    it, with the PyAEDT version a Mac does not have)."""
    repo, commit = Path(_get(plan, "code", "repo")), _get(plan, "code", "commit")
    if env is None:
        try:
            env = environment_state(repo)
        except EnvironmentStateError as exc:
            raise SubmitError(f"the plan's code {repo} cannot be read: {exc}") from None
        except PackageNotFoundError as exc:
            raise SubmitError(f"the installed PyAEDT version cannot be read: {exc}") from None
    if not isinstance(env, EnvironmentState):
        raise SubmitError(f"the code's state must be an EnvironmentState, got {env!r}")
    if env.commit != commit:
        raise SubmitError(f"the plan's code {repo} is at {env.commit}, not the plan's commit {commit}: every job runs "
                          "the code the plan froze")
    if env.dirty:
        raise SubmitError(f"the plan's code {repo} has uncommitted changes to tracked files; restore it to the plan's "
                          f"commit {commit}")
    return env


def _check_bridge(plan: Mapping) -> Path:
    """The plan's bridge, which must be its code checkout's sibling clone ``../bbridge`` (OR-044), as the planner
    admitted it; checked before any script is captured."""
    source, recorded = _get(plan, "code", "source_repo"), _get(plan, "bridge", "repo")
    try:
        expected = array_plan._sibling_bridge(Path(source)).resolve(strict=True)
        actual = Path(recorded).resolve(strict=True)
    except (OSError, RuntimeError, TypeError) as exc:
        raise SubmitError(f"the plan's bridge {recorded!r} or its code checkout's sibling clone cannot be reached "
                          f"({exc}) (OR-044)") from None
    if actual != expected:
        raise SubmitError(f"the plan's bridge {actual} is not its code checkout's sibling clone {expected} (OR-044): "
                          "a plan's scripts come from that clone only")
    return actual


def _plan_check(check: Any, *args: Any) -> Any:
    try:
        return check(*args)
    except array_plan.PlanError as exc:
        raise SubmitError(str(exc)) from None


def _array_class(plan: Mapping, class_name: str | None, indices: str | None) -> tuple[dict, list[int], bool]:
    """The class an array submission is of, its task indices and whether it is a rerun (``indices`` given)."""
    classes = _get(plan, "classes")
    tasks = _get(plan, "tasks")
    if not isinstance(classes, list) or not classes or not isinstance(tasks, list) or not all(
            isinstance(c, Mapping) and isinstance(c.get("name"), str) and isinstance(c.get("indices"), list)
            for c in classes):
        raise SubmitError("the plan's classes or tasks are not recorded as lists of records")
    by_name = {c["name"]: dict(c) for c in classes}
    names = ", ".join(by_name)
    if class_name is not None and class_name not in by_name:
        raise SubmitError(f"the plan has no class {class_name!r}; its classes are {names}")
    if indices is None:
        if class_name is None:
            if len(classes) != 1:
                raise SubmitError(f"the plan has the classes {names}: name the class of the array (--class)")
            class_name = classes[0]["name"]
        return by_name[class_name], sorted(by_name[class_name]["indices"]), False
    if not isinstance(indices, str):
        raise SubmitError(f"--indices takes the task indices as text such as 2,5 or 0-3, got {indices!r}")
    chosen = _plan_check(array_plan._parse_indices, indices, len(tasks), "--indices")
    if class_name is None:
        owners = sorted({c["name"] for c in classes for i in chosen if i in c["indices"]})
        if len(owners) != 1:
            raise SubmitError(f"--indices {indices} lie in the classes {owners}: a rerun is one class's array, so give "
                              "one rerun line per class")
        class_name = owners[0]
    outside = [i for i in chosen if i not in by_name[class_name]["indices"]]
    if outside:
        raise SubmitError(f"--indices {outside} are not in class {class_name} ({by_name[class_name]['indices']})")
    return by_name[class_name], chosen, True


def _format_indices(indices: Sequence[int]) -> str:
    """Slurm's array index list: 0-3,5,7-8."""
    parts: list[str] = []
    values = sorted(set(indices))
    start = prev = values[0]
    for value in values[1:] + [None]:
        if value is not None and value == prev + 1:
            prev = value
            continue
        parts.append(str(start) if start == prev else f"{start}-{prev}")
        if value is not None:
            start = prev = value
    return ",".join(parts)


def _check_reference(plan: Mapping, env: EnvironmentState, policy: str) -> Any:
    """A production array's HF-041 column-order reference, re-hashed and re-checked against the worktree's exporter
    files and the installed PyAEDT, and returned as read; a probe plan records none and runs no schema-2 check (None).
    """
    reference = _get(plan, "column_order_reference")
    if policy == "probe":
        if reference is not None:
            raise SubmitError("a probe plan takes no column-order reference (its schema-1 diagnostic writes no schema "
                              "2), but this plan records one")
        return None
    if not isinstance(reference, Mapping):
        raise SubmitError(f"a production plan records the HF-041 column-order reference, but this one records "
                          f"{reference!r}")
    copy, recorded = reference.get("copy"), reference.get("sha256")
    try:
        data = Path(copy).read_bytes()
    except (OSError, TypeError) as exc:
        raise SubmitError(f"the plan's column-order reference copy {copy!r} cannot be read ({exc})") from None
    if _sha256(data) != recorded:
        raise SubmitError(f"the plan's column-order reference copy {copy} has sha256 {_sha256(data)}, not the plan's "
                          f"{recorded} (HF-041)")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SubmitError(f"the plan's column-order reference copy {copy} is not JSON ({exc})") from None
    from bbsim import dataset_v2

    try:
        dataset_v2.check_reference_before_aedt(parsed, env.pyaedt_version, Path(_get(plan, "code", "repo")))
    except (ValueError, OSError) as exc:
        raise SubmitError(f"the plan's column-order reference no longer fits its code and PyAEDT: {_one_line(exc)} "
                          "(HF-041)") from None
    return parsed


def _read_log(run_dir: Path) -> list[dict]:
    path = run_dir / SUBMISSIONS_LOG
    if not path.exists():
        return []
    lines = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if not isinstance(record, dict) or not isinstance(record.get("kind"), str) \
                or not isinstance(record.get("id"), str):
            raise SubmitError(f"{path} line {number} is not a JSON object with a kind and an id; repair the log "
                              "before submitting more")
        lines.append(record)
    return lines


def _append_log(run_dir: Path, record: dict) -> None:
    with open(run_dir / SUBMISSIONS_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _plan_arrays(lines: Sequence[Mapping], plan_sha256: str) -> list[dict]:
    return [dict(line) for line in lines if line.get("kind") == "array" and line.get("plan_sha256") == plan_sha256]


def _resource(check: Any, value: Any, what: str) -> Any:
    try:
        check(value, what)
    except array_plan.PlanError as exc:
        raise SubmitError(str(exc)) from None
    return value


def _check_sbatch_args(plan: Mapping) -> list[str]:
    args = _get(plan, "slurm", "sbatch_args")
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise SubmitError(f"the plan's slurm.sbatch_args must be a list of strings, got {args!r}")
    try:
        licence_guard.check_user_sbatch_args(args)
    except licence_guard.GuardRefused as exc:
        raise SubmitError(f"the plan's sbatch_args: {exc}") from None
    named = {token.split("=", 1)[0] for token in args if token.startswith("--")}
    twice = sorted(named & set(PLAN_RESOURCE_OPTIONS))
    if twice:
        raise SubmitError(f"the plan's sbatch_args set {', '.join(twice)}, which the plan sets itself from --cores and "
                          "its classes (a rerun takes --mem, --time and --qos); sbatch would take one silently")
    return list(args)


def _is_refusal(exc: BaseException) -> bool:
    """A refusal reserved and submitted nothing; any other failure may have left a job behind."""
    return isinstance(exc, (SubmitError, licence_guard.GuardRefused))


def _unaccounted(guard: Any, plan_sha256: str, lines: Sequence[Mapping]) -> list[dict]:
    """This plan's first submissions (no rerun) that the guard's reservations show were or may have been made and that
    ``submissions.log`` has no line for: a reservation pending, uncertain or bound, or released with a job id, whose
    id and job id no log line names. One released with no job id (resolved as not submitted) is left out. Read with
    the guard's own reader; nothing is reserved or changed. Reruns are left out: an uncertain rerun is settled by the
    guard's admission, which refuses every slot while an uncertain reservation holds slots, not by this log."""
    try:
        records = guard._read_reservations()
    except licence_guard.GuardError as exc:
        raise SubmitError(f"the guard's reservations cannot be read, so whether this plan's jobs were submitted "
                          f"cannot be decided: {_one_line(exc)}") from None
    logged_reservations = {line.get("reservation") for line in lines if line.get("reservation")}
    logged_jobs = {line["id"] for line in lines}
    found = []
    for rec in records.values():
        context = rec.get("context") if isinstance(rec.get("context"), Mapping) else {}
        if context.get("source") != "bbsim.array_submit" or context.get("plan_sha256") != plan_sha256 \
                or context.get("rerun") is True:
            continue
        job = rec.get("job_id")
        if (rec["state"] == "released" and not job) or rec["id"] in logged_reservations or job in logged_jobs:
            continue
        found.append({"reservation": rec["id"], "state": rec["state"], "job_id": job, "kind": context.get("kind"),
                      "class": context.get("class")})
    return sorted(found, key=lambda item: item["reservation"])


def _kind_token(item: Mapping) -> str:
    return f"array:{item['class']}" if item["kind"] == "array" else str(item["kind"])


def _unaccounted_lines(items: Sequence[Mapping], plan: Mapping, plan_path: Path, plan_sha256: str,
                       root: Path) -> list[str]:
    """What settles ``_unaccounted`` submissions: a job the guard knows is recorded with the planner's
    ``--log-submission`` line (a command, ready to paste); one it does not know is first resolved with ``reconcile
    --resolve`` (comments: a person reads squeue and sacct first). Then ``remaining`` again."""
    code, run = shlex.quote(str(plan["code"]["repo"])), shlex.quote(str(plan["run_dir"]))
    guard_root = shlex.quote(str(root))
    out = []
    for item in items:
        what = f"class {item['class']}" if item["kind"] == "array" else f"the {item['kind']}"
        rid = item["reservation"]
        if item["job_id"]:
            out += [f"# STOP: {what} was submitted as job {item['job_id']} (reservation {rid}, {item['state']}), and "
                    f"{SUBMISSIONS_LOG} has no line for it: record it, then print what remains again:",
                    f"cd {code} && python plan_hfss_array.py --log-submission {run} {_kind_token(item)} "
                    f"{item['job_id']}"]
        else:
            out += [f"# STOP: {what} may have been submitted: reservation {rid} is {item['state']} and names no job. "
                    "Check squeue -u $USER and sacct for it, then resolve it with one of",
                    f"#   python -m bbsim.licence_guard --root {guard_root} reconcile --resolve {rid}=job:JOBID "
                    "--reason TEXT",
                    f"#   python -m bbsim.licence_guard --root {guard_root} reconcile --resolve {rid}=released "
                    "--reason TEXT",
                    "# and print what remains again; it then names the --log-submission line of a job:"]
    out.append(f"cd {code} && python -m bbsim.array_submit remaining {shlex.quote(str(plan_path))} {plan_sha256}")
    return out


def _unaccounted_refusal(items: Sequence[Mapping], plan: Mapping, root: Path) -> str:
    run = shlex.quote(str(plan["run_dir"]))
    parts = []
    for item in items:
        if item["job_id"]:
            parts.append(f"reservation {item['reservation']} ({item['state']}) was submitted as job {item['job_id']}, "
                         f"which {SUBMISSIONS_LOG} does not record: record it with plan_hfss_array.py "
                         f"--log-submission {run} {_kind_token(item)} {item['job_id']}")
        else:
            parts.append(f"reservation {item['reservation']} is {item['state']} and names no job: check squeue and "
                         f"sacct, then python -m bbsim.licence_guard --root {shlex.quote(str(root))} reconcile "
                         f"--resolve {item['reservation']}=job:JOBID (or =released) --reason TEXT")
    return "; ".join(parts)


# --- submission -------------------------------------------------------------------------------------------------------

def assembly_args(plan_path: Path, plan_sha256: str, plan: Mapping, choose: Sequence[str] = (),
                  allow_unqualified: Sequence[str] = (), tree: str | os.PathLike | None = None) -> list[str]:
    """The assembly job's arguments, in this order: ``--choose`` per choice, ``--allow-unqualified`` per override, then
    ``--tree``; each value nonempty with no control character, the lot parsed by the assembler's own parser and its
    choices read against the plan as the assembler reads them, with absolute paths (a job's working directory is not
    the submitter's); ``--tree`` refused for a probe plan. Raises ``SubmitError``."""
    from bbsim import assemble

    args: list[str] = []
    for option, values in (("--choose", choose), ("--allow-unqualified", allow_unqualified)):
        for value in values:
            args += [option, value]
    if tree is not None:
        args += ["--tree", os.fspath(tree)]
    for option, value in zip(args[::2], args[1::2]):
        if not isinstance(value, str) or not value or _CONTROL.search(value):
            raise SubmitError(f"the assembly's {option} {value!r} is empty or holds a control character (a newline, a "
                              "carriage return, a NUL...), which its job could not read back as one argument")
    stream = io.StringIO()
    try:
        with contextlib.redirect_stderr(stream):
            parsed = assemble._parser().parse_args(["--plan", str(plan_path), "--plan-sha256", plan_sha256, *args])
    except SystemExit:
        raise SubmitError(f"the assembly's arguments {args} are not the assembler's: "
                          f"{_one_line(stream.getvalue())}") from None
    try:
        assemble.parse_choices([assemble.load_plan(plan_path, plan_sha256)], parsed.choose, parsed.allow_unqualified,
                               absolute=True)
    except assemble.AssembleRefused as exc:
        raise SubmitError(f"the assembly's arguments are refused by the assembler: {exc}") from None
    if tree is not None:
        if not os.path.isabs(args[-1]):
            raise SubmitError(f"the assembly's --tree {args[-1]} must be an absolute path")
        if _get(plan, "policy") == "probe":
            raise SubmitError("the plan is a probe, whose assembly job reports and assembles no tree: no --tree")
    return args


def _parse_reextract(values: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Each ``--reextract INDEX=RECORD@SHA256`` as {index: (record, sha256)}: the index in decimal, the record an
    absolute path to a ``solved.json`` as spelled (it may hold ``=``; the digest follows the last ``@``), the sha256 of
    its bytes; one per index (OR-058)."""
    found: dict[str, tuple[str, str]] = {}
    for value in values:
        shown = f"--reextract {value!r} is not INDEX=RECORD@SHA256"
        if not isinstance(value, str):
            raise SubmitError(shown)
        if _CONTROL.search(value):
            raise SubmitError(f"{shown}: it holds a control character")
        key, equals, rest = value.partition("=")
        record, at, sha = rest.rpartition("@")
        if not equals or not at or not record:
            raise SubmitError(shown)
        if not _INDEX.fullmatch(key):
            raise SubmitError(f"{shown}: {key!r} is not a task index in decimal")
        if not os.path.isabs(record):
            raise SubmitError(f"{shown}: the record {record!r} is not an absolute path")
        if os.path.basename(record) != solve_record.RECEIPT_NAME:
            raise SubmitError(f"{shown}: the record {record!r} is not a solve record, a {solve_record.RECEIPT_NAME}")
        if not _HEX64.fullmatch(sha):
            raise SubmitError(f"{shown}: {sha!r} is not the record's sha256 (64 lowercase hex digits)")
        if key in found:
            raise SubmitError(f"--reextract names task {key} twice")
        found[key] = (record, sha)
    return found


def _reextract_sources(plan: Mapping, plan_path: Path, plan_sha256: str, requested: Mapping[str, tuple[str, str]],
                       reference: Any, guard_root: Path) -> dict:
    """Each requested task's source, read once and checked before anything is reserved: its receipt and seal
    (``solve_record.read_source_evidence``), the record against the plan task (``solve_record.record_problems``) and
    the source job against its stem, its start.json, its sealed checkpoint and its released lease
    (``solve_record.source_problems``). Never reads the source's ``project/``. Returns the map the job context
    carries: {index: {record, sha256, checkpoint_sha256}}, the last the seal's sha256 as read (OR-058, HF-058(2))."""
    found: dict[str, dict] = {}
    refused: list[str] = []
    for key in sorted(requested, key=int):
        index, (record, sha) = int(key), requested[key]
        job = os.path.dirname(record)
        try:
            evidence = solve_record.read_source_evidence(job)
        except solve_record.RecoveryRefused as exc:
            refused.append(f"task {index}'s source {job}: {_one_line(exc)}")
            continue
        try:
            cfg = array_plan.task_config(plan, index)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            refused.append(f"task {index}'s configuration cannot be built from the plan: {_one_line(exc)}")
            continue
        problems = solve_record.record_problems(evidence.receipt_bytes, sha, plan=plan, plan_path=plan_path,
                                                plan_sha256=plan_sha256, index=index, cfg=cfg, reference=reference)
        problems += solve_record.source_problems(job, plan=plan, plan_path=plan_path, plan_sha256=plan_sha256,
                                                 index=index, guard_root=guard_root, receipt_sha256=sha,
                                                 evidence=evidence)
        if problems:
            refused.append(f"task {index}'s record {record}: {'; '.join(problems)}")
            continue
        found[key] = {"record": record, "sha256": sha, "checkpoint_sha256": evidence.seal_sha256}
    if refused:
        raise SubmitError("no re-extraction is submitted: " + " | ".join(refused))
    return found


def submit(plan_path: Path, plan_sha256: str, what: str, *, class_name: str | None = None, indices: str | None = None,
           mem: str | None = None, time: str | None = None, qos: str | None = None, guard: Any,
           dependency: str | None = None, env: EnvironmentState | None = None, choose: Sequence[str] = (),
           allow_unqualified: Sequence[str] = (), tree: str | os.PathLike | None = None,
           reextract: Sequence[str] = ()) -> str:
    """Submit one job of the plan through ``guard`` (the module docstring's checks, then ``Guard.submit``) and log it.

    ``what`` is ``array`` (``class_name`` and the class's indices; with ``indices`` a rerun of those, its class found
    from them), ``monitor`` or ``assembly``; ``mem``, ``time`` and ``qos`` replace the class's (or the monitor's or the
    assembly's) for this job; ``choose``, ``allow_unqualified`` and ``tree``, the assembly's alone, become its
    ``extra_args`` (``assembly_args``). ``reextract``, a rerun's alone, holds one ``INDEX=RECORD@SHA256`` per index:
    the rerun re-extracts each task from its solve record instead of solving it (the module docstring; OR-058).
    ``env`` is the worktree's ``manifest.environment_state`` (read when None).
    Returns the job id. ``SubmitError`` and ``licence_guard.GuardRefused`` refuse with nothing reserved;
    ``GuardError`` is a failure with the reservation kept as the guard says; ``SubmissionNotLogged`` names a submitted
    job whose log line is missing."""
    if what not in WHATS:
        raise SubmitError(f"what must be one of {', '.join(WHATS)}, got {what!r}")
    if what != "assembly" and (choose or allow_unqualified or tree is not None):
        raise SubmitError(f"only the assembly takes --choose, --allow-unqualified and --tree; a {what} job does not")
    requested = None
    if reextract:
        if what != "array" or indices is None:
            raise SubmitError(f"--reextract is a rerun's (rerun --indices I,J --reextract I=RECORD@SHA256 ...), not "
                              f"{'a class' if what == 'array' else 'a ' + what}'s submission")
        requested = _parse_reextract(reextract)
    path, plan = read_plan(plan_path, plan_sha256)
    _check_root(plan, guard)
    state = _check_code(plan, env)
    bridge = _check_bridge(plan)
    run_dir = Path(plan["run_dir"])
    code = _get(plan, "code", "repo")
    policy = _get(plan, "policy")
    if policy not in ("probe", "production") or _get(plan, "probe") is not (policy == "probe"):
        raise SubmitError(f"the plan's policy {policy!r} and probe {plan.get('probe')!r} disagree")
    job_name, comment = _get(plan, "slurm", "job_name"), _get(plan, "slurm", "comment")
    if not isinstance(job_name, str) or not _JOB_NAME.fullmatch(job_name):
        raise SubmitError(f"the plan's slurm.job_name {job_name!r} is not bbsim_<name>")
    if not isinstance(comment, str) or not comment.startswith(licence_guard.MANAGED_COMMENT_PREFIX) \
            or _CONTROL.search(comment):
        raise SubmitError(f"the plan's slurm.comment {comment!r} does not start with "
                          f"{licence_guard.MANAGED_COMMENT_PREFIX}, which marks the plan's jobs for the guard")
    user_args = _check_sbatch_args(plan)
    if dependency is not None and (not isinstance(dependency, str) or not _DEPENDENCY.fullmatch(dependency)):
        raise SubmitError(f"--dependency {dependency!r} is not after[any|ok|notok]:JOBID[:JOBID...]")
    lines = _read_log(run_dir)
    resources: list[str]
    cls: dict | None = None
    chosen: list[int] | None = None
    rerun = False
    extra: list[str] = []
    slots = 0
    reference = None
    if what == "array":
        cls, chosen, rerun = _array_class(plan, class_name, indices)
        if requested is not None:
            wanted = {str(i) for i in chosen}
            outside = sorted((key for key in requested if key not in wanted), key=int)
            if outside:
                raise SubmitError(f"--reextract names task {', '.join(outside)}, which is not in --indices {indices}: "
                                  "one --reextract per index of the rerun")
            lacking = sorted((key for key in wanted if key not in requested), key=int)
            if lacking:
                raise SubmitError(f"--reextract gives no record for task {', '.join(lacking)} of --indices {indices}: "
                                  "one --reextract per index of the rerun")
        if not rerun:
            earlier = [line["id"] for line in _plan_arrays(lines, plan_sha256)
                       if line.get("class") == cls["name"] and line.get("rerun") is not True]
            if earlier:
                raise SubmitError(f"class {cls['name']} was submitted already as job {', '.join(map(str, earlier))} "
                                  f"({run_dir / SUBMISSIONS_LOG}); submit its failed indices with rerun --indices, and "
                                  f"print what remains of the plan's block with python -m bbsim.array_submit "
                                  f"remaining {shlex.quote(str(path))} {plan_sha256}")
            unsure = [item for item in _unaccounted(guard, plan_sha256, lines)
                      if item["kind"] == "array" and item["class"] == cls["name"]]
            if unsure:
                raise SubmitError(f"class {cls['name']} was or may have been submitted already, and nothing is "
                                  f"submitted until that is settled: {_unaccounted_refusal(unsure, plan, guard.root)}")
        throttle = cls.get("throttle")
        if isinstance(throttle, bool) or not isinstance(throttle, int) or throttle < 1:
            raise SubmitError(f"class {cls['name']}'s throttle {throttle!r} is not a positive integer")
        slots = min(throttle, len(chosen))
        cores = _get(plan, "slurm", "cores")
        if isinstance(cores, bool) or not isinstance(cores, int) or cores < 1:
            raise SubmitError(f"the plan's slurm.cores {cores!r} is not a positive integer")
        if time is not None:       # a rerun's --time is an asked time: the margin is added once, here (HF-059)
            asked = array_plan._seconds(_resource(array_plan._seconds, time, "time"), "time")
            time = array_plan._time_text(asked + array_plan.STOP_MARGIN_S)
            print(f"array_submit: rerun time asked {array_plan._time_text(asked)}, submitted {time} (the stop's "
                  f"{array_plan.STOP_MARGIN_S} s margin added)", file=sys.stderr)
        resources = [f"--cpus-per-task={cores}",
                     f"--mem={_resource(array_plan._mem, mem if mem is not None else cls.get('mem'), 'mem')}",
                     f"--time={_resource(array_plan._seconds, time if time is not None else cls.get('time'), 'time')}",
                     f"--qos={_resource(array_plan._qos, qos if qos is not None else cls.get('qos'), 'qos')}"]
        installed, planned = state.pyaedt_version, _get(plan, "code", "pyaedt_version")
        if installed != planned:
            raise SubmitError(f"the installed PyAEDT {installed!r} is not the plan's {planned!r}; every task refuses "
                              "it before AEDT")
        _plan_check(array_plan._check_cores, guard, cores)
        reference = _check_reference(plan, state, policy)
    else:
        if class_name is not None or indices is not None:
            raise SubmitError(f"a {what} job takes no class or indices")
        unsure = [item for item in _unaccounted(guard, plan_sha256, lines) if item["kind"] == what]
        if unsure:
            raise SubmitError(f"the {what} was or may have been submitted already, and nothing is submitted until "
                              f"that is settled: {_unaccounted_refusal(unsure, plan, guard.root)}")
        if what == "monitor":
            if _get(plan, "slurm", "monitor", "enabled") is not True:
                raise SubmitError("the plan runs no licence monitor (it was planned without --monitor-licences)")
            extra = [line["id"] for line in _plan_arrays(lines, plan_sha256)]
            if not extra:
                raise SubmitError(f"the licence monitor watches the plan's arrays, and no array of it is in "
                                  f"{run_dir / SUBMISSIONS_LOG} yet: submit the arrays first")
            planned_time, planned_mem, planned_qos = _get(plan, "slurm", "monitor", "time"), MONITOR_MEM, None
        else:
            extra = assembly_args(path, plan_sha256, plan, choose, allow_unqualified, tree)
            assembly = _get(plan, "slurm", "assembly")
            planned_time, planned_mem, planned_qos = (_get(plan, "slurm", "assembly", "time"),
                                                      _get(plan, "slurm", "assembly", "mem"), assembly.get("qos"))
        resources = ["--cpus-per-task=1",
                     f"--mem={_resource(array_plan._mem, mem if mem is not None else planned_mem, 'mem')}",
                     f"--time={_resource(array_plan._seconds, time if time is not None else planned_time, 'time')}"]
        chosen_qos = qos if qos is not None else planned_qos
        if chosen_qos is not None:
            resources.append(f"--qos={_resource(array_plan._qos, chosen_qos, 'qos')}")

    relpath = (licence_guard.BRIDGE_SCRIPTS_DIR / SCRIPTS[what]).as_posix()
    scripts = _get(plan, "bridge", "scripts")
    commit = _get(plan, "bridge", "commit")
    if not isinstance(scripts, Mapping) or relpath not in scripts:
        raise SubmitError(f"the plan records no bridge script {relpath}")
    data = capture_script(bridge, commit, relpath, scripts[relpath])
    reextract_map = None
    if requested is not None:
        if not array_plan.has_array_modes_line(data):
            raise SubmitError(f"the plan's array script {relpath} at bridge commit {commit} lacks the line "
                              f"{array_plan.ARRAY_MODES_LINE!r}: it would run a full solve where a re-extraction is "
                              "admitted, so none is submitted; a plan made before that line can rerun its tasks but "
                              "not re-extract them (OR-058)")
        reextract_map = _reextract_sources(plan, path, plan_sha256, requested, reference, guard.root)
    context = {"plan": str(path), "plan_sha256": plan_sha256, "kind": what, "class": cls["name"] if cls else None,
               "script": relpath, "script_sha256": scripts[relpath], "bridge_commit": commit, "extra_args": extra,
               "code_commit": _get(plan, "code", "commit"), "guard_dir": _get(plan, "guard_dir")}
    if reextract_map is not None:
        context.update(schema=JOB_SCHEMA, reextract=reextract_map)
    encoded = encode_job(context)

    argv = [f"--job-name={job_name}{JOB_NAME_SUFFIX[what]}", f"--comment={comment}"]
    if what == "array":
        argv.append(f"--array={_format_indices(chosen)}%{slots}")
    argv += [f"--chdir={code}",
             f"--output={run_dir / 'slurm'}/{'%x_%A_%a.out' if what == 'array' else '%x_%j.out'}", *resources]
    if dependency is not None:
        argv += [f"--dependency={dependency}", "--kill-on-invalid-dep=yes"]
    if what == "array":
        argv += user_args
    job = guard.submit(kind=what, slots=slots, cap=_get(plan, "licence_cap"), argv=argv, stdin=data,
                       env={CODE_DIR_ENV: code, JOB_ENV: encoded},
                       context={**context, "source": "bbsim.array_submit", "indices": chosen, "rerun": rerun,
                                "dependency": dependency})
    record = {"kind": what, "class": context["class"], "id": job, "utc": _now(), "script": relpath,
              "script_sha256": scripts[relpath], "bridge_commit": commit, "reservation": guard.last_reservation_id,
              "admitted": True, "plan_sha256": plan_sha256, "indices": chosen,
              "rerun": rerun if what == "array" else None, "dependency": dependency}
    if reextract_map is not None:
        record["reextract"] = reextract_map
    try:
        _append_log(run_dir, record)
    except OSError as exc:
        raise SubmissionNotLogged(f"job {job} was submitted (reservation {guard.last_reservation_id}), but its line "
                                  f"could not be written to {run_dir / SUBMISSIONS_LOG} ({exc}); record it with "
                                  f"plan_hfss_array.py --log-submission {run_dir} "
                                  f"{what + ':' + context['class'] if cls else what} {job}") from exc
    return job


def _after_stop(exc: BaseException, plan_path: Path, plan_sha256: str, *, guard: Any) -> str:
    """What a stopped ``--submit`` prints next: after a refusal (nothing reserved or submitted) what remains of the
    block, ready to paste; after any other failure no block, but what settles it (the ``--log-submission`` line of a
    job the guard knows, or ``reconcile --resolve`` first) and the command that prints what remains afterwards."""
    if _is_refusal(exc):
        try:
            return "Once the guard admits it, paste what remains:\n" + remaining_block(plan_path, plan_sha256,
                                                                                       guard=guard)
        except (SubmitError, licence_guard.GuardError, OSError) as err:
            return f"what remains cannot be printed ({_one_line(err)})"
    text = ("its result is uncertain or unrecorded: do what the message above says first (a reservation whose job is "
            "unknown is settled with python -m bbsim.licence_guard reconcile --resolve), and record a job that was "
            "submitted with plan_hfss_array.py --log-submission RUN KIND ID before anything is submitted again")
    try:
        path, plan = read_plan(plan_path, plan_sha256)
        items = _unaccounted(guard, plan_sha256, _read_log(Path(plan["run_dir"])))
        if items:
            return text + ":\n" + "\n".join(_unaccounted_lines(items, plan, path, plan_sha256, guard.root))
    except (SubmitError, licence_guard.GuardError, OSError, KeyError, TypeError, AttributeError):
        pass
    return (f"{text}; then print what remains with python -m bbsim.array_submit remaining "
            f"{shlex.quote(str(plan_path))} {plan_sha256}")


def submit_plan(plan_path: Path, plan_sha256: str, *, guard: Any, env: EnvironmentState | None = None) -> int:
    """The planner's ``--submit``: every class's array, the monitor when the plan runs one, then the assembly after
    every array (``afterany``), each through ``submit``. A refused or failed array stops there (exit 1): the arrays
    before it keep running, and what remains is printed as the block's STOP prints it. A monitor or an assembly that
    is not submitted is reported the same way (exit 1), and the arrays keep running."""
    failures = (SubmitError, SubmissionNotLogged, licence_guard.GuardError, OSError)
    try:
        _, plan = read_plan(plan_path, plan_sha256)
        names = [c["name"] for c in _get(plan, "classes")]
        monitor = _get(plan, "slurm", "monitor", "enabled") is True
    except (SubmitError, KeyError, TypeError) as exc:
        print(f"plan_hfss_array: --submit: refused: {_one_line(exc)}", file=sys.stderr)
        return 1
    arrays = []
    for name in names:
        try:
            job = submit(plan_path, plan_sha256, "array", class_name=name, guard=guard, env=env)
        except failures as exc:
            print(f"plan_hfss_array: --submit: class {name} was not submitted: {_one_line(exc)}. The arrays "
                  f"submitted before it ({', '.join(arrays) or 'none'}) keep running; no monitor or assembly was "
                  "submitted", file=sys.stderr)
            print(_after_stop(exc, plan_path, plan_sha256, guard=guard))
            return 1
        arrays.append(job)
        print(f"array {name}: job {job}")
    stopped: BaseException | None = None
    jobs = [("monitor", {})] if monitor else []
    jobs.append(("assembly", {"dependency": "afterany:" + ":".join(arrays)}))
    for what, kw in jobs:
        try:
            print(f"{what}: job {submit(plan_path, plan_sha256, what, guard=guard, env=env, **kw)}")
        except failures as exc:
            print(f"plan_hfss_array: --submit: the {what} was not submitted: {_one_line(exc)}; the arrays keep "
                  "running", file=sys.stderr)
            if stopped is None or (_is_refusal(stopped) and not _is_refusal(exc)):
                stopped = exc                   # a failure that may have left a job decides over a refusal
    if stopped is None:
        return 0
    print(_after_stop(stopped, plan_path, plan_sha256, guard=guard))
    return 1


def change_throttle(plan_path: Path, plan_sha256: str, array_id: str, throttle: int, *, guard: Any) -> None:
    """A live throttle change of one of this plan's arrays, through ``Guard.change_throttle`` with the plan's cap
    (admission repeated for an increase), logged in ``submissions.log``."""
    path, plan = read_plan(plan_path, plan_sha256)
    _check_root(plan, guard)
    run_dir = Path(plan["run_dir"])
    if not isinstance(array_id, str) or not _JOB_ID.fullmatch(array_id):
        raise SubmitError(f"the array's job id must be a plain number, got {array_id!r}")
    found = [line for line in _plan_arrays(_read_log(run_dir), plan_sha256) if line["id"] == array_id]
    if not found:
        raise SubmitError(f"job {array_id} is not an array of the plan {path} in {run_dir / SUBMISSIONS_LOG}")
    guard.change_throttle(array_id, throttle, cap=_get(plan, "licence_cap"))
    try:
        _append_log(run_dir, {"kind": "throttle", "class": found[-1].get("class"), "id": array_id,
                              "throttle": throttle, "utc": _now(), "plan_sha256": plan_sha256, "admitted": True})
    except OSError as exc:
        raise SubmissionNotLogged(f"array {array_id}'s throttle was changed to {throttle} through the guard (its "
                                  f"events.log in {guard.root} records it), but {run_dir / SUBMISSIONS_LOG} could not "
                                  f"record the change ({exc})") from exc


def remaining_block(plan_path: Path, plan_sha256: str, *, guard: Any) -> str:
    """What remains of the plan's printed block (``array_plan.submission_block``) after the jobs in
    ``submissions.log``: the classes not yet submitted, the monitor when the plan runs one and it is not in the log,
    and the assembly unless one follows the last class's array in the log; the classes already submitted appear as
    their literal ids, so the lines hold no variable they do not set. While ``guard`` holds a reservation of this plan
    that was or may have been submitted and the log has no line for it (``_unaccounted``), no block is printed, only
    what settles it, so nothing is printed to be submitted twice. Nothing is submitted here."""
    path, plan = read_plan(plan_path, plan_sha256)
    _check_root(plan, guard)
    lines = _read_log(Path(plan["run_dir"]))
    unsure = _unaccounted(guard, plan_sha256, lines)
    if unsure:
        try:
            return "\n".join(_unaccounted_lines(unsure, plan, path, plan_sha256, guard.root))
        except (KeyError, TypeError) as exc:
            raise SubmitError(f"the plan {path} cannot give its lines: {exc!r} is missing or malformed") from None
    names = [c.get("name") for c in _get(plan, "classes") if isinstance(c, Mapping)]
    admitted: dict[str, str] = {}
    last_array = -1
    for number, line in enumerate(lines):
        if line["kind"] == "array" and line.get("plan_sha256") == plan_sha256 and line.get("rerun") is not True \
                and line.get("class") in names:
            if not _JOB_ID.fullmatch(line["id"]):
                raise SubmitError(f"{SUBMISSIONS_LOG} names class {line['class']}'s job {line['id']!r}, not a job id")
            admitted[line["class"]] = line["id"]
            last_array = number
    ours = [(number, line["kind"]) for number, line in enumerate(lines) if line.get("plan_sha256") == plan_sha256]
    monitor_submitted = any(kind == "monitor" for _, kind in ours)
    assembly_submitted = len(admitted) == len(names) and any(kind == "assembly" and number > last_array
                                                             for number, kind in ours)
    monitor_needed = _get(plan, "slurm", "monitor", "enabled") is True and not monitor_submitted
    if len(admitted) == len(names) and assembly_submitted and not monitor_needed:
        return (f"nothing remains: every class, the assembly and any monitor of the plan {path} are in "
                f"{Path(plan['run_dir']) / SUBMISSIONS_LOG}")
    try:
        return array_plan.submission_block(path, plan_sha256, plan, admitted=admitted,
                                           monitor_submitted=monitor_submitted, assembly_submitted=assembly_submitted)
    except (KeyError, TypeError) as exc:
        raise SubmitError(f"the plan {path} cannot give its block: {exc!r} is missing or malformed") from None


def log_submission(run_dir: Path | str, kind: str, job_id: str) -> dict:
    """Record in ``<RUN>/submissions.log`` a job submitted by hand: ``kind`` is ``array:<class>``, ``monitor`` or
    ``assembly``, ``job_id`` the plain number sbatch printed. The line says ``admitted: false``: nothing is reserved
    and no admission is granted."""
    try:
        run = Path(os.fspath(run_dir)).resolve(strict=True)
        data = (run / "plan.json").read_bytes()
    except (OSError, RuntimeError, TypeError) as exc:
        raise SubmitError(f"{run_dir} holds no readable plan.json ({exc})") from None
    _, plan = read_plan(run / "plan.json", _sha256(data))
    what, sep, name = kind.partition(":") if isinstance(kind, str) else ("", "", "")
    classes = [c.get("name") for c in _get(plan, "classes") if isinstance(c, Mapping)]
    if what == "array" and sep and name in classes:
        cls = name
    elif what in ("monitor", "assembly") and not sep:
        cls = None
    else:
        raise SubmitError(f"KIND is array:<class> (the plan's classes: {', '.join(map(str, classes))}), monitor or "
                          f"assembly, got {kind!r}")
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise SubmitError(f"ID is the plain job number sbatch --parsable printed (without ;cluster), got {job_id!r}")
    record = {"kind": what, "class": cls, "id": job_id, "utc": _now(), "script": None, "script_sha256": None,
              "bridge_commit": None, "reservation": None, "admitted": False, "plan_sha256": _sha256(data),
              "indices": None, "rerun": None, "dependency": None}
    _append_log(run, record)
    return record


def log_submission_main(argv: Sequence[str]) -> int:
    """``plan_hfss_array.py --log-submission RUN KIND ID``: 0 recorded, 2 refused, 1 the log could not be written."""
    parser = argparse.ArgumentParser(prog="plan_hfss_array.py --log-submission", allow_abbrev=False,
                                     description="Record a job submitted by hand (no admission, admitted: false).")
    parser.add_argument("run", metavar="RUN")
    parser.add_argument("kind", metavar="KIND", help="array:<class>, monitor or assembly")
    parser.add_argument("job_id", metavar="ID")
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        record = log_submission(args.run, args.kind, args.job_id)
    except SubmitError as exc:
        print(f"plan_hfss_array: refused: {_one_line(exc)}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"plan_hfss_array: {_one_line(exc)}", file=sys.stderr)
        return 1
    print(f"recorded {args.kind} job {record['id']} in {Path(args.run).resolve() / SUBMISSIONS_LOG} with admitted: "
          "false: the guard reserved nothing for it (OR-045)")
    return 0


# --- the job's side: job-field ---------------------------------------------------------------------------------------

def _checkout_state(repo: Path) -> tuple[str, bool]:
    """``HEAD`` and whether tracked files differ from it, by the git commands of ``manifest.environment_state``."""
    head = _git(repo, "rev-parse", "--verify", "HEAD")
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if head.returncode != 0 or status.returncode != 0:
        raise SubmitError(f"git cannot read the code {repo}: {_git_error(head if head.returncode else status)}")
    return head.stdout.decode().strip(), bool(status.stdout.strip())


def job_field(name: str, *, environ: Mapping[str, str] | None = None, root: Path | None = None,
              module_root: Path | None = None) -> str:
    """One value of the job's context, after checking the context against its plan, the code and the guard.

    ``environ`` is the job's environment (``os.environ``), ``root`` the shared guard (``licence_guard.DEFAULT_ROOT``),
    ``module_root`` the checkout this module was imported from (tests name the plan's worktree).

    ``name`` is one of ``JOB_KEYS`` or ``REEXTRACT_FIELDS``: ``reextract_record`` and ``reextract_sha256`` give this
    task's entry of a re-extraction's map, the task being ``SLURM_ARRAY_TASK_ID``, and an empty value when the
    context holds no map; a map without this task refuses, as does a map naming a task outside the context's class
    for every name (OR-058)."""
    env = os.environ if environ is None else environ
    if name not in JOB_FIELDS:
        raise SubmitError(f"job-field takes one of {', '.join(JOB_FIELDS)}, not {name!r}")
    text = env.get(JOB_ENV)
    if not text:
        raise SubmitError(f"{JOB_ENV} is not set: this job was not submitted by python -m bbsim.array_submit")
    context = decode_job(text)
    path, plan = read_plan(context["plan"], context["plan_sha256"])

    given = env.get(CODE_DIR_ENV)
    if not given:
        raise SubmitError(f"{CODE_DIR_ENV} is not set: this job was not submitted by python -m bbsim.array_submit")
    try:
        code = Path(given).resolve(strict=True)
        planned = Path(_get(plan, "code", "repo")).resolve(strict=True)
    except (OSError, RuntimeError, TypeError) as exc:
        raise SubmitError(f"{CODE_DIR_ENV}={given} or the plan's code cannot be reached ({exc})") from None
    if code != planned:
        raise SubmitError(f"{CODE_DIR_ENV}={given} is not the plan's code {planned}")
    here = Path(module_root if module_root is not None else REPO_ROOT).resolve()
    if here != code:
        raise SubmitError(f"this module was imported from {here}, not the plan's code {code}: run python from "
                          f"{CODE_DIR_ENV}")
    commit = _get(plan, "code", "commit")
    if context["code_commit"] != commit:
        raise SubmitError(f"the job context's code commit {context['code_commit']} is not the plan's {commit}")
    head, dirty = _checkout_state(code)
    if head != commit:
        raise SubmitError(f"the plan's code {code} is at {head}, not the plan's commit {commit}")
    if dirty:
        raise SubmitError(f"the plan's code {code} has uncommitted changes to tracked files")

    value = env.get(licence_guard.GUARD_ENV)
    if not value:
        raise SubmitError(f"{licence_guard.GUARD_ENV} is not set: the guard sets it on every job it submits")
    shared = Path(root if root is not None else licence_guard.DEFAULT_ROOT)
    try:
        here_root, shared_root = Path(value).resolve(strict=True), shared.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SubmitError(f"{licence_guard.GUARD_ENV}={value} or the shared guard {shared} cannot be reached "
                          f"({exc})") from None
    claims = {licence_guard.GUARD_ENV: here_root, "the job context's guard_dir": Path(context["guard_dir"]).resolve(),
              "the plan's guard_dir": Path(str(_get(plan, "guard_dir"))).resolve()}
    for what, claimed in claims.items():
        if claimed != shared_root:
            raise SubmitError(f"{what} {claimed} is not the shared guard {shared_root}: a second guard cannot bypass "
                              "the cap (OR-045)")

    if context["bridge_commit"] != _get(plan, "bridge", "commit"):
        raise SubmitError(f"the job context's bridge commit {context['bridge_commit']} is not the plan's "
                          f"{_get(plan, 'bridge', 'commit')}")
    scripts = _get(plan, "bridge", "scripts")
    expected = (licence_guard.BRIDGE_SCRIPTS_DIR / SCRIPTS[context["kind"]]).as_posix()
    recorded = scripts.get(expected) if isinstance(scripts, Mapping) else None
    if context["script"] != expected or recorded != context["script_sha256"]:
        raise SubmitError(f"the job context's script {context['script']} ({context['script_sha256']}) is not the "
                          f"plan's {context['kind']} script {expected} ({recorded})")
    names = [c.get("name") for c in _get(plan, "classes") if isinstance(c, Mapping)]
    if context["kind"] == "array" and context["class"] not in names:
        raise SubmitError(f"the job context's class {context['class']!r} is not one of the plan's classes "
                          f"{', '.join(map(str, names))}")
    if context["kind"] != "array" and context["class"] is not None:
        raise SubmitError(f"a {context['kind']} job's context names no class, but this one names {context['class']!r}")
    reextract = context.get("reextract")
    if reextract is not None:
        members = next((c.get("indices") for c in _get(plan, "classes")
                        if isinstance(c, Mapping) and c.get("name") == context["class"]), None)
        members = {str(i) for i in members} if isinstance(members, list) else set()
        outside = [key for key in reextract if key not in members]
        if outside:
            raise SubmitError(f"the job context's re-extraction map names task {', '.join(outside)}, which is not in "
                              f"class {context['class']}'s indices")

    if name in REEXTRACT_FIELDS:
        if reextract is None:
            return ""
        task = env.get("SLURM_ARRAY_TASK_ID")
        if not isinstance(task, str) or not _INDEX.fullmatch(task):
            raise SubmitError(f"SLURM_ARRAY_TASK_ID is {task!r}, not an array task index: this re-extraction's task "
                              "cannot be told")
        if task not in reextract:
            raise SubmitError(f"the job context's re-extraction map has no entry for this task, SLURM_ARRAY_TASK_ID "
                              f"{task} (it names {', '.join(reextract)})")
        value = reextract[task]["record" if name == "reextract_record" else "sha256"]
        if "\n" in value or "\r" in value or "\0" in value:
            raise SubmitError(f"the job context's {name} holds a newline, carriage return or NUL")
        return value

    raw = context[name]
    values = raw if isinstance(raw, list) else ["" if raw is None else str(raw)]
    for item in values:
        if "\n" in item or "\r" in item or "\0" in item:
            raise SubmitError(f"the job context's {name} holds a newline, carriage return or NUL, which a shell cannot "
                              "read back as one value")
    if isinstance(raw, list) and "" in raw:
        raise SubmitError(f"the job context's {name} holds an empty element, which a shell reading one per line cannot "
                          "tell from no element")
    return "\n".join(values)


# --- the CLI ----------------------------------------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m bbsim.array_submit", allow_abbrev=False,
                                description="Submit a job-array plan's jobs through the licence guard (OR-045).")
    p.add_argument("--root", type=Path, default=None,
                   help=f"the shared guard directory, its default {licence_guard.DEFAULT_ROOT} and the only one "
                        "taken (OR-045)")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("submit", allow_abbrev=False, help="submit one array (a class), the monitor or the assembly")
    s.add_argument("plan", type=Path)
    s.add_argument("sha256")
    s.add_argument("what", choices=WHATS)
    s.add_argument("--class", dest="class_name", metavar="NAME", help="the array's class (A1, A2, ...)")
    s.add_argument("--dependency", metavar="DEP", help="after[any|ok|notok]:JOBID[:JOBID...], with "
                                                       "--kill-on-invalid-dep=yes")
    s.add_argument("--choose", action="append", default=[], metavar="[PLAN_SHA256:]INDEX=JOB",
                   help="the assembly's: the assembler's --choose (repeatable)")
    s.add_argument("--allow-unqualified", action="append", default=[], metavar="[PLAN_SHA256:]INDEX",
                   help="the assembly's: the assembler's convergence override (repeatable; OR-027)")
    s.add_argument("--tree", metavar="PATH", help="the assembly's: the tree to write, an absolute path")
    r = sub.add_parser("rerun", allow_abbrev=False, help="submit indices of one class again, as a new array")
    r.add_argument("plan", type=Path)
    r.add_argument("sha256")
    r.add_argument("--indices", required=True, metavar="I,J", help="task indices of one class: 2,5 or 0-3")
    r.add_argument("--mem", help="replaces the class's memory (OUT_OF_MEMORY)")
    r.add_argument("--time", help="replaces the class's asked time limit (TIMEOUT); 180 s is added to it")
    r.add_argument("--qos", help="replaces the class's QOS")
    r.add_argument("--reextract", action="append", default=[], metavar="I=RECORD@SHA256",
                   help="re-extract task I from its solve record (its solved.json and that file's sha256) instead of "
                        "solving it; one per index of --indices (OR-058)")
    t = sub.add_parser("throttle", allow_abbrev=False, help="change the throttle of one of the plan's arrays")
    t.add_argument("plan", type=Path)
    t.add_argument("sha256")
    t.add_argument("array_id", metavar="ARRAY_ID")
    t.add_argument("throttle", type=int)
    rest = sub.add_parser("remaining", allow_abbrev=False, help="print what remains of the plan's block, after the "
                                                                "jobs in submissions.log")
    rest.add_argument("plan", type=Path)
    rest.add_argument("sha256")
    j = sub.add_parser("job-field", allow_abbrev=False, help="one value of this job's context, verified")
    j.add_argument("name", choices=JOB_FIELDS)
    return p


def main(argv: list[str] | None = None, *, scheduler: Any = None, env: EnvironmentState | None = None,
         environ: Mapping[str, str] | None = None, module_root: Path | None = None, licences: Any = None) -> int:
    """The CLI. ``scheduler``, ``env`` (the worktree's state), ``environ``, ``module_root`` and ``licences`` replace
    Slurm, the worktree's ``environment_state``, a job's environment, this module's checkout and the licence server
    lmutil reads (tests; OR-045)."""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:                    # argparse has printed its message
        return 2 if exc.code else 0
    try:
        root = _plan_check(array_plan.check_shared_guard,
                           args.root if args.root is not None else licence_guard.DEFAULT_ROOT, "--root")
        if args.command == "job-field":
            value = job_field(args.name, environ=environ, root=root, module_root=module_root)
            # A list prints one line per element and nothing for none (extra_args, read with while read)
            sys.stdout.write(value + "\n" if value or args.name != "extra_args" else "")
            return 0
        guard = licence_guard.Guard(root, scheduler if scheduler is not None else licence_guard.SlurmScheduler(),
                                    licences=licences)
        if args.command == "remaining":
            print(remaining_block(args.plan, args.sha256, guard=guard))
            return 0
        if args.command == "throttle":
            change_throttle(args.plan, args.sha256, args.array_id, args.throttle, guard=guard)
            print(f"THROTTLE {args.array_id} {args.throttle}")
            return 0
        if args.command == "rerun":
            what = "array"
            job = submit(args.plan, args.sha256, what, indices=args.indices, mem=args.mem, time=args.time,
                         qos=args.qos, guard=guard, env=env, reextract=args.reextract)
        else:
            what = args.what
            job = submit(args.plan, args.sha256, what, class_name=args.class_name, dependency=args.dependency,
                         guard=guard, env=env, choose=args.choose, allow_unqualified=args.allow_unqualified,
                         tree=args.tree)
        print(job)
        print(f"array_submit: {args.command} {what}: job {job}, reservation {guard.last_reservation_id} in "
              f"{guard.root}", file=sys.stderr)
        return 0
    except (SubmitError, licence_guard.GuardRefused) as exc:
        print(f"array_submit: refused: {_one_line(exc)}", file=sys.stderr)
        return 2
    except (licence_guard.GuardError, SubmissionNotLogged, OSError) as exc:
        print(f"array_submit: {_one_line(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
