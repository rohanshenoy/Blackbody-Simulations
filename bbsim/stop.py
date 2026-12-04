"""The one-shot TERM/USR1 handler with a deadline (HF-059).

A run is stopped by Slurm in one of two ways: a scancel or the time limit's TERM, with SIGKILL ``KILL_WAIT_S`` later;
or the array script's ``--signal=B:USR1@120`` warning, ``SIGNAL_LEAD_S`` before the time limit's TERM. The first of
either becomes a recorded stop: {signal, utc, deadline}, one log line, and ``SystemExit(143)`` (TERM) or
``SystemExit(138)`` (USR1, Linux's 128 + 10 as a constant, whatever this platform numbers it). The deadline is 27 s
after the TERM and 117 s after the USR1, ``DEADLINE_MARGIN_S`` short of the kill. A signal is dated when the handler
runs, except one the licence guard's hold kept: the hold tells the handler (its ``arrival`` attribute) when Python
took it, just before delivering it at the lift, so the time the hold adds after that counts against the deadline as it
does against Slurm's kill (HF-059). Python takes a signal only between bytecodes in the main thread: one that came
during a native call (an AEDT call) is dated when the call returned, held or not.

Every later delivery is logged and only tightens the deadline (TERM after USR1: now + 27 s). It never raises, so a
second signal cannot abort the stop halfway through the ``finally`` blocks that release the launch lease. Neither does
a first signal that comes inside a session's way out (between ``begin_way_out`` and ``end_way_out``): the normal
release is already under way, and the recorded deadline cuts its remaining waits.

A stop swallowed on its way up (by an error handler that returns False for a ``SystemExit``) still ends the run:
``check`` raises it again at bbsim's own checkpoints, and once raised, by the handler or again by ``check`` or
``raise_stop``, the run ends with the stop's code whatever ``main`` then returns (``ending_code``). A stop taken inside
a way out and never raised leaves ``main``'s own code: the run it came at the end of finished. ``run_main`` ends a
stopped run with ``os._exit`` after flushing, so an ``atexit`` handler blocked on a desktop the stop has killed
(PyAEDT's own) cannot hold the job past SIGKILL.

Handlers run in the main thread only, between bytecodes, and the module's state is only ever changed there: no lock
is taken anywhere, since a handler that interrupted a lock's holder would wait on itself. This module imports nothing
from bbsim; the licence guard takes ``deadline`` as a plain callable.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, NoReturn

log = logging.getLogger("bbsim.stop")

KILL_WAIT_S = 30           # Slurm's KillWait: SIGKILL this long after the TERM
SIGNAL_LEAD_S = 120        # the array script's --signal=B:USR1@120, pinned equal to its header
DEADLINE_MARGIN_S = 3      # the stop's deadline is this much short of the kill
LOCK_MARGIN_S = 5          # no locked section starts within this of the deadline (equal to the licence guard's)
EXIT_TERM = 143            # 128 + SIGTERM (15)
EXIT_USR1 = 138            # 128 + SIGUSR1 on Linux (10), a constant: on the Mac signal.SIGUSR1 is 30

WAY_OUT_STAGE = "way out"  # the stage of a stop whose first delivery came inside a session's way out

_BUDGET_S = {"SIGTERM": KILL_WAIT_S - DEADLINE_MARGIN_S, "SIGUSR1": SIGNAL_LEAD_S - DEADLINE_MARGIN_S}
_EXIT = {"SIGTERM": EXIT_TERM, "SIGUSR1": EXIT_USR1}


@dataclass
class Stop:
    """A recorded stop. ``signal``, ``utc`` and ``stage`` are the first delivery's, ``utc`` dated when Python took the
    signal (the guard's recorder, for a held one); ``deadline`` (``time.monotonic``) is the tightest of every
    delivery's, each counted from that time; ``report`` is the stop's outcome, set by the licence guard's stop.

    ``stage`` is ``"way out"`` for a first delivery inside a way out, else the stage last marked. ``interrupted_stage``
    is the stage last marked at the first delivery either way, so a way-out stop still says whose way out it was (two
    sessions in one run). ``monotonic`` is the first delivery's time as dated (``time.monotonic``), from which the time
    the stop has used is measured."""

    signal: str
    utc: str
    deadline: float
    stage: str | None = None
    deliveries: list[dict] = field(default_factory=list)
    report: dict | None = None
    interrupted_stage: str | None = None
    monotonic: float | None = None


class _State:
    def __init__(self) -> None:
        self.stop: Stop | None = None
        self.stage: str | None = None
        self.way_out = False
        self.raised = False         # the stop has been raised as SystemExit at least once (ending_code)
        self.hooks: list[Callable[[], None]] = []
        self.arrival: tuple[int, float, str] | None = None     # told by the guard's hold for the next delivery


_state = _State()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _signal_name(signum: int) -> str:
    return "SIGTERM" if signum == signal.SIGTERM else "SIGUSR1"


def _quietly(emit: Callable[[], None]) -> None:
    """Log without ever raising: a signal that lands while the main thread is writing to the same stream makes the
    write raise (``RuntimeError: reentrant call``), and that must not replace the stop's ``SystemExit`` or turn a
    later delivery into a raise."""
    try:
        emit()
    except Exception:  # noqa: BLE001
        pass


def _arrival(signum: int, monotonic: float, utc: str) -> None:
    """When Python took the next delivery of ``signum`` (``time.monotonic`` and UTC): the licence guard's hold calls
    this, as ``_handle.arrival``, just before it delivers a signal it held (HF-059). The handler takes it for that
    delivery only, and only for the same signal; one slot, so a different signal handled in between drops it and the
    delivery is dated when it runs."""
    _state.arrival = (int(signum), float(monotonic), str(utc))


def _handle(signum: int, frame: Any) -> None:
    now = time.monotonic()
    told, _state.arrival = _state.arrival, None
    came, utc = (told[1], told[2]) if told is not None and told[0] == signum else (now, _utc_now())
    name = _signal_name(signum)
    current = _state.stop
    first = current is None
    if first:
        stage = WAY_OUT_STAGE if _state.way_out else _state.stage
        current = Stop(signal=name, utc=utc, deadline=came + _BUDGET_S[name], stage=stage,
                       deliveries=[{"signal": name, "utc": utc}], interrupted_stage=_state.stage, monotonic=came)
        _state.stop = current
    else:
        current.deliveries.append({"signal": name, "utc": utc})
        current.deadline = min(current.deadline, came + _BUDGET_S[name])
    left = current.deadline - now
    _quietly(lambda: log.warning("stop: %s at %s, deadline in %.1f s", name, utc, left))
    if not first or _state.way_out:
        return
    for hook in list(_state.hooks):
        try:
            hook()
        except Exception as exc:  # noqa: BLE001 - a hook's failure must not stop the others or the raise
            _quietly(lambda: log.warning("stop: quiesce hook %r failed: %s: %s", hook, type(exc).__name__, exc,
                                         exc_info=True))
    _state.raised = True
    raise SystemExit(_EXIT[current.signal])


_handle.arrival = _arrival  # type: ignore[attr-defined]  # what the guard's hold calls before a held delivery


def install() -> Callable[[], None]:
    """Install the TERM and USR1 handlers and return the function that puts the previous ones back. Outside the main
    thread, where Python allows no handler, nothing changes and the returned function does nothing. The restore leaves
    the recorded stop alone: ``run_main`` reads it after ``main`` has restored the handlers."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = {s: signal.signal(s, _handle) for s in (signal.SIGTERM, signal.SIGUSR1)}

    def restore() -> None:
        for s, handler in previous.items():
            signal.signal(s, signal.SIG_DFL if handler is None else handler)

    return restore


def current() -> Stop | None:
    return _state.stop


def deadline() -> float | None:
    """The current stop's deadline (``time.monotonic``), or None without a stop: the callable the guard takes, read
    again at every wait so that a later delivery's tightening reaches it."""
    return None if _state.stop is None else _state.stop.deadline


def exit_code() -> int | None:
    """143 for a stop that began with TERM, 138 for one that began with USR1, None without a stop."""
    return None if _state.stop is None else _EXIT[_state.stop.signal]


def raise_stop() -> NoReturn:
    """Raise the recorded stop as ``SystemExit(exit_code())``, inside a way out too, and count it as raised for
    ``ending_code``: for code that refuses to go on under a stop (a session that will not start). Runs no quiesce
    hook. Without a stop it is a programming error (RuntimeError)."""
    if _state.stop is None:
        raise RuntimeError("raise_stop: no stop is recorded")
    _state.raised = True
    raise SystemExit(_EXIT[_state.stop.signal])


def check() -> None:
    """Raise ``SystemExit(exit_code())`` when a stop is recorded and no way out is open: a stop swallowed on its way
    up still ends the run at bbsim's next checkpoint. Runs no quiesce hook."""
    if _state.stop is not None and not _state.way_out:
        raise_stop()


def ending_code(code: Any) -> int:
    """The exit status of a run that ends with ``code`` (what ``main`` returned, or its ``SystemExit``'s code): the
    stop's 143 or 138 once a recorded stop has been raised, so a stop swallowed into a return still ends the run with
    its code; else ``code`` as ``sys.exit`` reads it (None is 0, anything not an int is 1). A stop taken inside a way out
    and never raised leaves ``main``'s own code. The runners use it for their records and last line, ``run_main`` for
    the process, so the three agree."""
    if _state.stop is not None and _state.raised:
        return _EXIT[_state.stop.signal]
    if code is None:
        return 0
    return code if isinstance(code, int) else 1


def mark_stage(name: str) -> None:
    """Record the run's current stage (a later stop takes it as its own), then ``check()``. A stop already recorded
    keeps the stage it came in."""
    _state.stage = name
    check()


def begin_way_out() -> None:
    """A session's normal way out has begun: until ``end_way_out``, a first signal records and tightens the deadline
    but does not raise."""
    _state.way_out = True


def end_way_out() -> None:
    """Close the way-out window (harmless when none is open), so that a signal during a later session raises again."""
    _state.way_out = False


def add_quiesce_hook(fn: Callable[[], None]) -> Callable[[], None]:
    """Register ``fn`` to run inside the handler just before it raises: on the first delivery only, never inside the
    way out and never on a later delivery, in registration order. A hook's exception is logged and ignored. Returns
    the function that removes this registration (harmless when called again)."""
    _state.hooks.append(fn)

    def remove() -> None:
        for i, hook in enumerate(_state.hooks):
            if hook is fn:
                del _state.hooks[i]
                return

    return remove


def reset() -> None:
    """Forget the stop, the stage, the way out and every hook: for tests, and for a second ``main`` in one process.
    The handlers stay as they are."""
    global _state
    _state = _State()


def _flush() -> None:
    """Flush every logging handler, then stdout and stderr, never raising. The loggers are a snapshot taken in one
    call, and a walk that fails anyway (a logger made by another thread while it runs) still leaves the streams to be
    flushed: plan mode's last line is on stdout."""
    loggers = [logging.getLogger()]
    try:
        loggers += [lg for lg in list(logging.Logger.manager.loggerDict.values()) if isinstance(lg, logging.Logger)]
    except Exception:  # noqa: BLE001
        pass
    for logger in loggers:
        for handler in list(logger.handlers):
            try:
                handler.flush()
            except Exception:  # noqa: BLE001
                pass
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.flush()
        except Exception:  # noqa: BLE001
            pass


def run_main(main: Callable[[], int]) -> NoReturn:
    """Run ``main`` and end the process. Without a stop, ``sys.exit`` with ``main``'s code, as before: ``atexit``
    handlers run. With a stop, flush every logging handler, stdout and stderr, then ``os._exit``, past every ``atexit``
    handler, with ``ending_code``: the stop's 143 or 138 once it was raised, whatever ``main`` then returned; else
    ``main``'s own code (a stop taken inside a way out, after which the run finished). Another exception out of
    ``main`` under a stop is printed and counts as code 1; a code that is not an int is printed, as ``sys.exit``
    would."""
    try:
        code: Any = main()
    except SystemExit as exc:
        code = exc.code
    except BaseException:
        if _state.stop is None:
            raise
        _quietly(traceback.print_exc)
        code = 1
    if _state.stop is None:
        sys.exit(code)
    status = ending_code(code)
    if code is not None and not isinstance(code, int) and not _state.raised:
        _quietly(lambda: print(code, file=sys.stderr))
    try:
        _flush()
    finally:
        os._exit(status)
