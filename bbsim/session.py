"""Own exactly one headless AEDT session per job, under a launch lease of the licence guard, and always release it."""
from __future__ import annotations

import inspect
import logging
import math
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bbsim import licence_guard, stop

log = logging.getLogger(__name__)

# Without these the session could open a blank project or attach to another user's desktop on the node.
ESSENTIAL_KWARGS = ("project", "version", "non_graphical", "new_desktop")
# PyAEDT 1.7.0's own default for settings.desktop_launch_timeout (generic/settings.py); cold starts took 43 to 77 s
DEFAULT_LAUNCH_TIMEOUT_S = 120.0
# An ansysedt inside a Slurm job is an interactive scheduler job: it takes its cores from this variable, else from
# SLURM_TASKS_PER_NODE, which is 1 under --ntasks=1, whatever PyAEDT asks of the solve (HF-060)
TASKS_PER_NODE_ENV = "ANSYSEM_TASKS_PER_NODE"


_open: list[licence_guard.LaunchLease] = []     # the launch leases of the sessions open in this process, innermost last


def active_launch_lease() -> str | None:
    """The launch lease ID of the innermost AEDT session open in this process, or None outside one (HF-058): what a
    runner records as its run's lease, with or without a stop."""
    return str(_open[-1]) if _open else None


def launch_timeout_setting(launch_timeout_s: Any) -> int:
    """PyAEDT's ``settings.desktop_launch_timeout`` for ``launch_timeout_s``: a finite number of seconds above 0,
    rounded up, since PyAEDT keeps an int and the wait must never be shorter than asked (HF-057)."""
    value = launch_timeout_s
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"launch_timeout_s must be a finite number of seconds above 0, got {value!r}")
    return math.ceil(value)


def cores_setting(cores: Any) -> int | None:
    """``cores`` for ``ANSYSEM_TASKS_PER_NODE``: None, or an int of at least 1; a bool is not a count (HF-060)."""
    if cores is None:
        return None
    if isinstance(cores, bool) or not isinstance(cores, int) or cores < 1:
        raise ValueError(f"cores must be an int of at least 1, or None, got {cores!r}")
    return cores


def require_essential_kwargs(callable_obj: Any, extra: tuple[str, ...] = ()) -> None:
    """Raise if the installed Hfss() does not accept the arguments the headless session depends on."""
    params = inspect.signature(callable_obj).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return
    missing = [k for k in (*ESSENTIAL_KWARGS, *extra) if k not in params]
    if missing:
        raise RuntimeError(
            f"installed PyAEDT Hfss() does not accept {missing}; this runner needs a PyAEDT release with the "
            f"project/design/version/new_desktop arguments (PyAEDT >= 0.10). Signature: {inspect.signature(callable_obj)}"
        )


def supported_kwargs(callable_obj: Any, wanted: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Keep only keyword arguments that ``callable_obj`` accepts.

    PyAEDT renamed constructor arguments across releases; the HPC version is not
    pinned yet, so unsupported names are dropped with a warning rather than crashing.
    """
    params = inspect.signature(callable_obj).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(wanted), []
    kept = {k: v for k, v in wanted.items() if k in params}
    dropped = sorted(set(wanted) - set(kept))
    return kept, dropped


@contextmanager
def aedt_session(project_path: Path | None, design: str | None, version: str = "2025.2",
                 non_graphical: bool = True, *, cleanup_wait_s: float = 120.0,
                 scope_observer: Any = None, launch_timeout_s: float = DEFAULT_LAUNCH_TIMEOUT_S,
                 cores: int | None = None) -> Iterator[Any]:
    """Start a new headless AEDT desktop under a launch lease, open ``project_path``, and release everything on exit.

    ``project_path=None`` starts with a new empty project (used by the smoke test).
    ``new_desktop=True`` asks for a desktop of our own, but PyAEDT 1.7.0 lets PYAEDT_DESKTOP_PORT and
    PYAEDT_PROCESS_ID override it (desktop.py), so the job would run in, and on release close, another job's AEDT.
    Every PYAEDT_* variable is therefore removed from this process first, whoever the caller is.

    Every owned AEDT start takes a launch lease from the shared licence guard (OR-045, HF-057): without
    ``BBSIM_LICENCE_GUARD`` naming the shared guard the session is refused before ``Hfss()`` is called, and without
    ``BBSIM_GUARD_RESERVATION`` it takes a direct one-slot reservation of its own. The launch scope is recorded before
    ``Hfss()``, and the desktop's process and its descendants after it. The outer ``finally`` covers a constructor that
    raises as well as an error in the body: it releases the desktop when one exists, then polls the scope every 2 s for
    up to ``cleanup_wait_s`` and releases the lease only once the scope has stopped; otherwise the lease stays held and
    the scope it saw is logged (HF-058(2)). ``scope_observer`` replaces this host's ``/proc`` observer, for tests.

    ``launch_timeout_s`` becomes PyAEDT's ``settings.desktop_launch_timeout`` before ``Hfss()`` (HF-057); a value that
    is not a finite number above 0 is refused before the lease.

    ``cores`` (HF-060): an int of at least 1 sets ``ANSYSEM_TASKS_PER_NODE`` to it in this process's environment just
    before ``Hfss()``, which PyAEDT 1.7.0 starts ansysedt with (``subprocess.Popen`` with no ``env=``); Ansys's own
    override for an interactive scheduler job. The lease identity records it, and once ``Hfss()`` has returned one line
    logs the value the desktop's ``/proc/<pid>/environ`` holds. The previous value is put back, or the variable
    removed, when the session ends, a stop included (pure Python, no AEDT call). None leaves the environment as it is;
    a bool, a non-int or a value below 1 is refused before the lease. The Slurm request, the guard's cores rule and the
    launch scope are unchanged.

    A stop (``bbsim.stop``, HF-059). The stage is marked ``launch`` before ``Hfss()``, and the stop's ``deadline`` (the
    live callable) is the guard's. Once a stop is recorded no session starts: ``SystemExit`` with the stop's code
    before the lease. A stop recorded in the constructor, the body or ``release_desktop`` takes the stop's way out:
    no ``_record_processes``, no note and no ``release_desktop``, so no AEDT call and no lock-taking note; the guard's
    ``stop_lease_scope`` signals the launch scope and releases the lease by verified cleanup, or keeps it held
    (HF-058(2)). Its report is the stop's ``report`` and the lease's ``stop_report``, and the lease is not settled
    again. Without a stop, the session's own way out opens once ``release_desktop`` has returned: a signal then is
    recorded, not raised, and its deadline cuts the settle, which hands the lease over to the stop. The way out closes
    after the settle. The stop's report names its lease (``lease``), whichever way out took it; a stop in the way out
    whose settle ended on its own reports the lease as its record stands. The refusal to start under a stop, and a
    stop's closed lock window, raise the stop (``stop.raise_stop``), so the run ends with its code.

    While the session is open, ``active_launch_lease()`` gives its launch lease's ID (HF-058).

    On the way up through PyAEDT a quiesce hook, run by the stop's handler before it raises, makes PyAEDT's
    destructors no-ops and empties its desktop registry, so neither its error handler nor a freed object calls AEDT.
    ``settings.enable_error_handler`` is forced off, so that its decorator re-raises the stop. Known limit: an AEDT
    call PyAEDT makes on purpose in a ``finally`` of its own (``Desktop.active_design``) still runs, one call wide.
    """
    launch_timeout = launch_timeout_setting(launch_timeout_s)
    cores = cores_setting(cores)
    if stop.current() is not None:
        log.warning("stop: %s recorded; no AEDT session starts (project %s, design %s)", stop.current().signal,
                    project_path, design)
        stop.raise_stop()
    stale = sorted(k for k in os.environ if k.startswith("PYAEDT_"))
    if stale:
        log.warning("Removing %s from the environment so PyAEDT starts its own desktop", ", ".join(stale))
        for k in stale:
            del os.environ[k]
    identity = {"tool": "bbsim.session.aedt_session",
                "project": str(project_path) if project_path is not None else None,
                "design": design, "version": version, "non_graphical": bool(non_graphical)}
    if cores is not None:
        identity["ansysem_tasks_per_node"] = str(cores)
    held: list[licence_guard.LaunchLease] = []
    removers: list = []
    saved_tasks: list[str | None] = []      # the variable's value before the session set it (HF-060)
    try:
        with licence_guard.launch_lease_from_env(identity, cleanup_wait_s=cleanup_wait_s, observer=scope_observer,
                                                 deadline=stop.deadline) as lease:
            held.append(lease)
            _open.append(lease)
            hfss = None
            try:
                from ansys.aedt.core import Hfss, settings  # lazy: the pure modules must import without PyAEDT

                removers.append(stop.add_quiesce_hook(_quiesce_pyaedt))
                # On an exception inside one of its own methods PyAEDT releases every desktop it knows (HPC step 4a
                # lost its session to a failed mesh-statistics export). This session owns the desktop; it is released
                # here. A stop depends on it too: it must make no AEDT call on its way up (HF-059).
                if hasattr(settings, "release_on_exception"):
                    settings.release_on_exception = False
                # A settings file (~/pyaedt_settings.yaml, read at import) can turn the error handler on; PyAEDT's
                # decorator would then return False for a stop's SystemExit instead of raising it (HF-059).
                if hasattr(settings, "enable_error_handler"):
                    if settings.enable_error_handler is not False:
                        log.warning("PyAEDT settings.enable_error_handler was %r; set False, so a stop raised inside "
                                    "PyAEDT is re-raised (HF-059)", settings.enable_error_handler)
                    settings.enable_error_handler = False
                if hasattr(settings, "desktop_launch_timeout"):
                    settings.desktop_launch_timeout = launch_timeout
                else:
                    log.warning("This PyAEDT has no settings.desktop_launch_timeout; launch_timeout_s = %s is not "
                                "applied", launch_timeout_s)
                wanted = dict(
                    project=str(project_path) if project_path is not None else None,
                    design=design,
                    version=version,
                    non_graphical=non_graphical,
                    new_desktop=True,
                    close_on_exit=True,
                    remove_lock=True,
                )
                require_essential_kwargs(Hfss.__init__, extra=("design",) if design is not None else ())
                kwargs, dropped = supported_kwargs(Hfss.__init__, wanted)
                if dropped:
                    log.warning("This PyAEDT's Hfss() does not accept %s; continuing without them", dropped)
                lease.guard.begin_launch_scope(lease, identity)
                log.info("Starting AEDT %s non_graphical=%s project=%s design=%s under launch lease %s (launch timeout "
                         "%d s)", version, non_graphical, project_path, design, lease, launch_timeout)
                stop.mark_stage("launch")
                if cores is not None:
                    saved_tasks.append(os.environ.get(TASKS_PER_NODE_ENV))    # kept before it is replaced
                    os.environ[TASKS_PER_NODE_ENV] = str(cores)
                try:
                    hfss = Hfss(**kwargs)
                except BaseException as exc:
                    if stop.current() is None:      # under a stop, no lock-taking note (HF-059)
                        _note(lease, "constructor_raised", error=f"{type(exc).__name__}: {exc}")
                    raise
                stop.check()                        # a stop swallowed inside the constructor ends the session here
                if cores is not None:
                    _log_desktop_tasks(lease, hfss, cores)
                _record_processes(lease, hfss)
                yield hfss
            finally:
                _way_out(lease, hfss)
    except licence_guard.LockWindowClosed as exc:
        if stop.current() is None:
            raise
        # A stop's closed lock window is the stop's outcome, not a guard refusal (HF-059): the stop's own report says
        # whether the lease was released by verified cleanup or stays held (HF-058(2)).
        report = held[0].stop_report if held else None
        if report is None:
            log.warning("stop: the guard's lock window closed (%s); launch lease %s stays held", exc,
                        held[0] if held else "(none taken)")
        else:
            log.warning("stop: the guard's lock window closed (%s); launch lease %s: the stop's outcome %s (%s)", exc,
                        held[0], report["outcome"], report["reason"])
        stop.raise_stop()
    finally:
        _put_back_tasks(saved_tasks)            # first: the way out is still open, or a stop is recorded
        for remove in removers:
            remove()
        for i, opened in enumerate(_open):
            if held and opened is held[0]:
                del _open[i]
                break
        stop.end_way_out()
        current = stop.current()
        if current is not None and current.report is None and held:
            # The stop came in this session's way out: the settle handed the lease over to it, or ended on its own.
            current.report = held[0].stop_report if held[0].stop_report is not None else _settled_report(held[0])
            current.report.setdefault("lease", str(held[0]))


def _way_out(lease: licence_guard.LaunchLease, hfss: Any) -> None:
    """The session's way out: without a stop, record the processes, ``release_desktop`` and open the stop's way-out
    window for the settle; under a stop, recorded before or during any of it, the stop's way out instead (HF-059)."""
    try:
        if hfss is not None and stop.current() is None:
            _record_processes(lease, hfss)          # solver processes started since construction
            if stop.current() is None:
                try:
                    hfss.release_desktop(close_projects=True, close_desktop=True)
                    log.info("AEDT session released")
                except Exception as exc:  # noqa: BLE001 - must not mask the original error
                    log.exception("release_desktop failed")
                    if stop.current() is None:
                        _note(lease, "release_desktop_failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        if stop.current() is None:
            stop.begin_way_out()
        else:
            _stop_launch_scope(lease)


def _stop_launch_scope(lease: licence_guard.LaunchLease) -> None:
    """The stop's way out (HF-059, HF-058(2)): no AEDT call and no note. A lease found already released is left as it
    is, its old scope never signalled; otherwise the guard's stop signals the launch scope and releases the lease only
    by verified cleanup. Its report is kept on the stop and on the lease, which is then not settled again."""
    log.warning("stop: stopping the launch scope without AEDT")
    try:
        rec = lease.guard.lease(lease)              # read without the lock
    except Exception:  # noqa: BLE001 - unreadable here: the stop reads it again and holds when in doubt
        rec = {}
    if rec.get("state") == licence_guard.LEASE_RELEASED:
        report = {"outcome": rec.get("outcome"), "killed": [], "survivors": [], "scope_empty_after_s": None,
                  "release": False, "seconds_used": 0.0,
                  "reason": f"the lease was already released (outcome {rec.get('outcome')}) before the stop; its old "
                            "launch scope is not signalled"}
        log.info("stop: launch lease %s: %s", lease, report["reason"])
    else:
        report = licence_guard.stop_lease_scope(lease.guard, lease, deadline=stop.deadline)
        log.info("stop: launch lease %s %s: %s", lease, report["outcome"], report["reason"])
    report.setdefault("lease", str(lease))
    lease.stop_report = report
    current = stop.current()
    if current is not None:
        current.report = report
    lease.settled = True


def _settled_report(lease: licence_guard.LaunchLease) -> dict:
    """The report of a stop that came in the session's way out while the settle ended on its own (HF-059, HF-058(2)):
    the lease as its record stands, read without the lock; the record's outcome once released, else ``held``. The stop
    signalled nothing and released nothing itself."""
    try:
        rec = lease.guard.lease(lease)
    except Exception:  # noqa: BLE001 - unreadable here: reported held, as the guard holds when in doubt
        rec = {}
    released = rec.get("state") == licence_guard.LEASE_RELEASED
    return {"lease": str(lease), "outcome": rec.get("outcome") if released else "held", "killed": [], "survivors": [],
            "scope_empty_after_s": None, "release": False, "seconds_used": 0.0,
            "reason": "the stop came in the session's way out, after release_desktop; the settle "
                      + ("released the lease by its own cleanup check" if released else "kept the lease held")}


def _put_back_tasks(saved: list[str | None]) -> None:
    """``ANSYSEM_TASKS_PER_NODE`` as it was before the session set it: its earlier value, or removed (HF-060)."""
    if not saved:
        return
    previous = saved.pop()
    if previous is None:
        os.environ.pop(TASKS_PER_NODE_ENV, None)
    else:
        os.environ[TASKS_PER_NODE_ENV] = previous


def _log_desktop_tasks(lease: licence_guard.LaunchLease, hfss: Any, cores: int) -> None:
    """One line: the cores set for ansysedt and the value its ``/proc/<pid>/environ`` holds, the evidence that the
    variable reached it (HF-060). Read on the normal path only, never under a stop; it cannot fail the session."""
    pid, seen = None, None
    try:
        pid = getattr(getattr(hfss, "desktop_class", None), "aedt_process_id", None)
        if not isinstance(pid, bool) and isinstance(pid, int) and pid > 0:
            seen = lease.guard.observer.environ_value(pid, TASKS_PER_NODE_ENV)
    except Exception:  # noqa: BLE001 - evidence only: unreadable is logged as such
        seen = None
    log.info("%s=%d set for ansysedt; the desktop %s sees %s", TASKS_PER_NODE_ENV, cores, pid,
             "unreadable" if seen is None else seen)


def _quiesce_pyaedt() -> None:
    """The stop's quiesce hook (HF-059), run by its handler before the stop is raised: pure Python, no AEDT call, no
    import. First PyAEDT's two destructors that reach AEDT (``AedtObjWrapper.__del__``, the plugin's
    ``ReleaseAedtObject``, and ``Desktop.__del__``) become no-ops on their classes; only then is the desktop registry
    emptied, since clearing it can free a desktop at once. With no registered desktop, PyAEDT's error handler reads no
    AEDT messages on its way up. Under a stop ``release_desktop`` is skipped and AEDT is killed, so neither is needed
    again. Modules PyAEDT has not loaded have nothing to quiesce."""
    for module, name in (("ansys.aedt.core.internal.grpc_plugin_dll_class", "AedtObjWrapper"),
                         ("ansys.aedt.core.desktop", "Desktop")):
        cls = getattr(sys.modules.get(module), name, None)
        if isinstance(cls, type):
            cls.__del__ = _no_aedt_call
    registry = getattr(sys.modules.get("ansys.aedt.core.internal.desktop_sessions"), "_desktop_sessions", None)
    if isinstance(registry, dict):
        registry.clear()


def _no_aedt_call(self: Any) -> None:
    """A destructor that does nothing: under a stop nothing freed may call AEDT (HF-059)."""


def _note(lease: licence_guard.LaunchLease, event: str, **details: Any) -> None:
    try:
        lease.guard.note_lease(lease, event, **details)
    except Exception:  # noqa: BLE001 - the lease stays held whatever is noted; never mask the session's error
        log.exception("launch lease %s: could not record %s", lease, event)


def _record_processes(lease: licence_guard.LaunchLease, hfss: Any) -> None:
    """Record the desktop's process (``hfss.desktop_class.aedt_process_id``) and its descendants in the lease."""
    try:
        pid = getattr(getattr(hfss, "desktop_class", None), "aedt_process_id", None)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            _note(lease, "no_desktop_pid", value=repr(pid))
            return
        observer = lease.guard.observer
        desktop = observer.process(pid)
        found = [{"pid": pid, "start": desktop.get("start") if desktop else None, "role": "desktop",
                  **({"comm": desktop.get("comm")} if desktop else {})}]
        found += [{**child, "role": "descendant"} for child in observer.descendants(pid)]
        lease.guard.set_lease_processes(lease, found)
    except Exception:  # noqa: BLE001 - the launch cgroup still decides cleanup; without it, cleanup stays unknown
        log.exception("launch lease %s: the desktop's processes could not be recorded", lease)


def pyaedt_version() -> str:
    """The installed PyAEDT's version string, exactly as ``aedt_versions`` records it; needs no AEDT session, so a
    run can compare it with a column-order reference before copying anything."""
    import ansys.aedt.core as core

    return str(getattr(core, "__version__", "unknown"))


def aedt_versions(hfss: Any) -> dict[str, str]:
    versions = {"pyaedt": pyaedt_version()}
    try:
        versions["aedt"] = str(hfss.odesktop.GetVersion())
    except Exception as exc:  # noqa: BLE001
        versions["aedt"] = f"unknown ({exc})"
    return versions
