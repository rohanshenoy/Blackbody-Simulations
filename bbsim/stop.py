"""The one-shot TERM/USR1 handler with a deadline (HF-059).

A run is stopped by Slurm in one of two ways: a scancel or the time limit's TERM, with SIGKILL ``KILL_WAIT_S`` later;
or the array script's ``--signal=B:USR1@120`` warning, ``SIGNAL_LEAD_S`` before the time limit's TERM. The first of
either becomes a recorded stop: {signal, utc, deadline}, one log line, and ``SystemExit(143)`` (TERM) or
``SystemExit(138)`` (USR1, Linux's 128 + 10 as a constant, whatever this platform numbers it). The deadline is 27 s
after the TERM's arrival and 117 s after the USR1's, ``DEADLINE_MARGIN_S`` short of the kill.

A signal is dated at its arrival, not when Python takes it (HF-059). Python runs a handler only in the main thread,
between bytecodes, so a signal that came during a native call (every AEDT call) is taken when the call returns, and one
the licence guard's hold kept is taken at the lift; a deadline counted from then is late by that much. CPython's C
handler, which runs at once in whichever thread the kernel hands the signal to, writes the signal's number to the
wakeup descriptor, here a private file in ``/tmp`` made at the first ``install`` and never closed, and the kernel sets
the file's mtime at that write. One dating pass reads the unread bytes: the newest is dated by the mtime ("stamped"),
every earlier one at the clear point, the last moment at which no byte was unread ("clear point"), and every one at the
clear point after a clock step, a lost wakeup slot, a size that would not settle or a failed read. A signal whose byte
never comes, and every signal when the file cannot be used (reported once, at install), is dated at the clear point
("not stamped"). Uncertain dates are therefore early, never late. The guard's hold reaches the same pass through the
handler's ``held_arrival`` attribute ("held"), and at its lift tells the handler, through ``arrival``, the date of each
signal it delivers again and of each it found pending in the kernel ("hold start"). The stop's signal, utc and exit code
are the first-arrived signal's; its deadline is the least, over every dated arrival, of that arrival plus its own
signal's budget, so USR1 then TERM 1 s later gives the TERM's arrival + 27 s.

Every later delivery is logged and only tightens the deadline. It never raises, so a second signal cannot abort the
stop halfway through the ``finally`` blocks that release the launch lease. Neither does a first signal that comes
inside a session's way out (between ``begin_way_out`` and ``end_way_out``): the normal release is already under way,
and the recorded deadline cuts its remaining waits.

A stop swallowed on its way up (by an error handler that returns False for a ``SystemExit``) still ends the run:
``check`` raises it again at bbsim's own checkpoints, and once raised, by the handler or again by ``check`` or
``raise_stop``, the run ends with the stop's code whatever ``main`` then returns (``ending_code``). A stop taken inside
a way out and never raised leaves ``main``'s own code: the run it came at the end of finished. ``run_main`` ends a
stopped run with ``os._exit`` after flushing, so an ``atexit`` handler blocked on a desktop the stop has killed
(PyAEDT's own) cannot hold the job past SIGKILL.

Handlers run in the main thread only, between bytecodes, and the module's state is only ever changed there: no lock
is taken anywhere, since a handler that interrupted a lock's holder would wait on itself, and the dating waits at most
``WAIT_BUDGET_S`` in all. This module imports nothing from bbsim; the licence guard takes ``deadline`` as a plain
callable.
"""
from __future__ import annotations

import logging
import math
import os
import signal
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field, replace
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

# The arrival file and its dating (HF-059).
ARRIVAL_DIR = "/tmp"           # a fixed local directory, never tempfile.gettempdir(): TMPDIR may be network storage
SELF_CHECK_WAIT_S = 0.2        # install's self-check: its byte's mtime read this long after the write ...
STAMP_TOLERANCE_S = 0.020      # ... must lie within this of the write; also the clock step's fixed part
STEP_RATE = 500e-6             # the clock step's part per second since the clear point (macOS slews realtime alone)
SETTLE_S = 0.001               # a pass's second fstat at least this long after its first, slept whole or not at all
PASS_READS = 3                 # a pass's reads before an unsettled size or mtime dates every unread byte early
SPIN_READS = 5                 # re-reads for a handler run before its own byte landed ...
SPIN_WINDOW_S = 0.010          # ... within this
WAIT_BUDGET_S = 0.020          # all of one dating's waits together

STAMPED = "stamped"            # the newest unread byte, by its mtime
HELD = "held"                  # stamped by the guard's recorder during a hold
HOLD_START = "hold start"      # pending in the kernel through a hold: the hold's start
CLEAR_POINT = "clear point"    # an earlier byte, a clock step, the slot lost, an unsettled size or a failed read
NOT_STAMPED = "not stamped"    # no byte after the spin, or no usable file
_DATED = (STAMPED, HELD)       # the line's dated form; every other value is an early bound ("arrived after")

_BUDGET_S = {"SIGTERM": KILL_WAIT_S - DEADLINE_MARGIN_S, "SIGUSR1": SIGNAL_LEAD_S - DEADLINE_MARGIN_S}
_EXIT = {"SIGTERM": EXIT_TERM, "SIGUSR1": EXIT_USR1}


@dataclass
class Stop:
    """A recorded stop. ``signal`` and ``utc`` are the first-arrived signal's, ``utc`` its arrival as dated (stamped
    by the kernel, or an early bound when that cannot be known); ``stage`` is the first delivery's; ``deadline``
    (``time.monotonic``) is the least, over every dated arrival, of that arrival plus its own signal's budget, and only
    ever tightens; ``report`` is the stop's outcome, set by the licence guard's stop. Each ``deliveries`` entry is one
    handler run, in the order Python took them: its signal, ``utc`` (its arrival as dated), ``taken_utc`` (when Python
    took it) and ``dated_by``.

    ``stage`` is ``"way out"`` for a first delivery inside a way out, else the stage last marked. ``interrupted_stage``
    is the stage last marked at the first delivery either way, so a way-out stop still says whose way out it was (two
    sessions in one run). ``monotonic`` is the first-arrived signal's arrival as dated (``time.monotonic``), from which
    the time the stop has used is measured."""

    signal: str
    utc: str
    deadline: float
    stage: str | None = None
    deliveries: list[dict] = field(default_factory=list)
    report: dict | None = None
    interrupted_stage: str | None = None
    monotonic: float | None = None


@dataclass(frozen=True)
class _Arrival:
    """A signal's arrival as dated: ``monotonic`` (``time.monotonic``), ``utc``, ``dated_by``, and ``seq``, its byte's
    place in the arrival file (the order of arrival), None for a date with no byte of its own."""

    signum: int
    monotonic: float
    utc: str
    dated_by: str
    seq: int | None = None


def _order(arrival: _Arrival) -> tuple[float, float]:
    """Which arrival came first: the earlier date, then the earlier byte (a date with no byte last)."""
    return arrival.monotonic, math.inf if arrival.seq is None else arrival.seq


class _Wake:
    """The process's arrival file (HF-059): made at the first ``install`` in the main thread and never closed (CPython's
    C handler reads the slot's number before it writes, so a closed descriptor could be reused and take a stray byte),
    kept across ``reset`` and later installs. ``offset`` counts the bytes read; the clear point (``cp_mono``,
    ``cp_real_ns``) is the last moment at which no byte was unread; ``passes`` counts handler and recorder runs, so a
    clear point is moved only if none ran in between; ``seq`` counts the bytes dated, in file order."""

    def __init__(self) -> None:
        self.made = False
        self.fd: int | None = None
        self.file_ok = False
        self.slot_ok = False
        self.reason: str | None = None
        self.warned = False
        self.offset = 0
        self.cp_mono: float | None = None
        self.cp_real_ns: int | None = None
        self.passes = 0
        self.seq = 0
        self.busy = False

    @property
    def usable(self) -> bool:
        return self.file_ok and self.slot_ok


_wake = _Wake()


class _State:
    def __init__(self) -> None:
        self.stop: Stop | None = None
        self.stage: str | None = None
        self.way_out = False
        self.raised = False         # the stop has been raised as SystemExit at least once (ending_code)
        self.hooks: list[Callable[[], None]] = []
        self.queues: dict[int, list[_Arrival]] = {signal.SIGTERM: [], signal.SIGUSR1: []}   # dated, not yet taken
        self.told: list[_Arrival] = []      # dates told by the guard's hold, each for the next byte of its signal
        self.dated: list[_Arrival] = []     # every delivery's arrival as dated
        self.version = 0                    # bumped at every arrival added anywhere above
        self.pending: list[tuple[int, float, str]] = []     # handler runs not yet dated: (signum, taken, taken_utc)
        self.handling = False               # a handler's run is under way: a nested one leaves its work to it


_state = _State()


# The seams the tests replace: the clocks, the waits and the file and slot calls.

def _mono() -> float:
    return time.monotonic()


def _real_ns() -> int:
    return time.time_ns()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _fstat(fd: int) -> Any:
    return os.fstat(fd)


def _pread(fd: int, n: int, offset: int) -> bytes:
    return os.pread(fd, n, offset)


def _mkstemp() -> tuple[int, str]:
    return tempfile.mkstemp(dir=ARRIVAL_DIR)


def _set_slot(fd: int) -> int:
    return signal.set_wakeup_fd(fd, warn_on_full_buffer=False)


def _put_slot(fd: int) -> None:
    signal.set_wakeup_fd(fd)


def _tick() -> None:
    """A Python-level call: a handler pending in Python runs at its first bytecode."""


def _utc_of_ns(ns: int) -> str:
    seconds, rest = divmod(int(ns), 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=rest // 1000).isoformat(
        timespec="milliseconds")


def _utc_now() -> str:
    return _utc_of_ns(_real_ns())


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


# The arrival file (HF-059).

def _make_file(w: _Wake) -> None:
    """Make the arrival file and check that the kernel stamps it at the write; on failure ``w.reason`` says why."""
    try:
        fd, path = _mkstemp()
    except Exception as exc:  # noqa: BLE001 - reported once, at install; the run goes on
        w.reason = f"the arrival file could not be made in {ARRIVAL_DIR}: {type(exc).__name__}: {exc}"
        return
    try:
        os.unlink(path)
        os.write(fd, b"\0")
        wrote = _real_ns()
        _sleep(SELF_CHECK_WAIT_S)
        st = _fstat(fd)
        apart = abs(st.st_mtime_ns - wrote) / 1e9
        if apart > STAMP_TOLERANCE_S:
            w.reason = (f"the self-check's mtime lies {apart * 1000:.1f} ms from its write, beyond "
                        f"{STAMP_TOLERANCE_S * 1000:g} ms")
        else:
            os.set_blocking(fd, False)
            w.offset = st.st_size           # the self-check's byte counts as read
            w.fd, w.file_ok = fd, True
            return
    except Exception as exc:  # noqa: BLE001
        w.reason = f"the arrival file's self-check failed: {type(exc).__name__}: {exc}"
    try:
        os.close(fd)
    except OSError:
        pass


def _claim_slot(w: _Wake) -> Callable[[], None]:
    """Set the arrival file as the wakeup descriptor; return the function that puts the previous one back, only if the
    slot still holds ours. A slot another owner holds is put back at once, and the file is not used."""
    w.slot_ok = False
    if not w.file_ok:
        return lambda: None
    try:
        previous = _set_slot(w.fd)
    except Exception as exc:  # noqa: BLE001
        w.reason = f"the wakeup slot could not be set: {type(exc).__name__}: {exc}"
        return lambda: None
    if previous not in (-1, w.fd):
        try:
            _put_slot(previous)
        except Exception:  # noqa: BLE001
            pass
        w.reason = f"the wakeup slot holds descriptor {previous}"
        return lambda: None
    w.slot_ok = True

    def restore_slot() -> None:
        try:
            found = _set_slot(w.fd)
            if found == w.fd:
                if previous != w.fd:
                    _put_slot(previous)
            else:
                _put_slot(found)            # a later owner's: left as it was
        except Exception:  # noqa: BLE001
            pass

    return restore_slot


def _set_clear_point(w: _Wake) -> None:
    """At install: every unread byte discarded and the clear point set, its time taken before its fstat."""
    mono, real = _mono(), _real_ns()
    if w.file_ok:
        try:
            w.offset = _fstat(w.fd).st_size
        except Exception:  # noqa: BLE001
            pass
    w.cp_mono, w.cp_real_ns = mono, real


def _note_clear() -> None:
    """Move the clear point to now if no byte is unread: in the main thread only, never inside a handler's run, its
    time taken before its one ``fstat``, then a Python-level call so that a pending handler runs first; it moves only
    if no handler ran in between, and never backwards."""
    w, st = _wake, _state
    if w.cp_mono is None or st.handling or w.busy or threading.current_thread() is not threading.main_thread():
        return
    seen = w.passes
    mono, real = _mono(), _real_ns()
    _tick()
    if w.usable and _fstat(w.fd).st_size != w.offset:
        return
    if w.passes != seen or st.handling or mono < w.cp_mono:
        return
    w.cp_mono, w.cp_real_ns = mono, real


def clear_point_filter(record: logging.LogRecord) -> bool:
    """The run log handler's filter (``run_frequency``'s ``_setup_logging``): each main-thread record moves the clear
    point (HF-059). It always passes the record on, and never raises an error of its own."""
    try:
        _note_clear()
    except Exception:  # noqa: BLE001
        pass
    return True


# Dating (HF-059).

class _Waits:
    """One dating's waits, ``WAIT_BUDGET_S`` in all, counted as the larger of what was asked and what the clock
    shows."""

    def __init__(self) -> None:
        self.start = _mono()
        self.asked = 0.0

    def sleep(self, seconds: float, whole: bool = False) -> bool:
        """Sleep ``seconds``, cut to what is left of the budget; with ``whole``, all of them or, when less is left,
        none. True if it slept."""
        left = WAIT_BUDGET_S - max(self.asked, _mono() - self.start)
        if not whole:
            seconds = min(seconds, left)
        elif seconds > left + 1e-9:
            return False
        if seconds <= 1e-9:
            return False
        self.asked += seconds
        _sleep(seconds)
        return True


def _slot_holds_ours(w: _Wake) -> bool:
    """The slot still holds the arrival file; one not ours is put back at once, and the file is not used again."""
    found = _set_slot(w.fd)
    if found == w.fd:
        return True
    _put_slot(found)
    w.slot_ok = False
    return False


def _stepped(w: _Wake, mono: float, real: int) -> bool:
    """``real - mono`` has moved since the clear point by more than the tolerance and its rate part."""
    since = max(0.0, mono - w.cp_mono)
    moved = (real - w.cp_real_ns) / 1e9 - (mono - w.cp_mono)
    return abs(moved) > STAMP_TOLERANCE_S + STEP_RATE * since


def _take_told(signum: int) -> _Arrival | None:
    """The first date told for ``signum`` (the guard's hold, in arrival order), removed."""
    told = _state.told
    for i, arrival in enumerate(told):
        if arrival.signum == signum:
            del told[i]
            _state.version += 1
            return arrival
    return None


def _pass(w: _Wake, waits: _Waits, taken: float, taken_utc: str) -> bool:
    """Read every unread byte and date it into its signal's queue: a byte told by the guard takes the told date, the
    newest otherwise its mtime, every earlier one the clear point; all of them the clear point after a clock step, a
    lost slot, or a size and mtime that did not settle in ``PASS_READS`` reads. A read settles only when the whole
    ``SETTLE_S`` was slept between its two fstats; with less of the budget left it sleeps none and is unsettled. Bytes
    of other signals are dated and dropped. Returns False when the file could not be read (an error)."""
    try:
        ours = _slot_holds_ours(w)
        for _ in range(PASS_READS):
            start = w.offset
            first = _fstat(w.fd)
            n = first.st_size - start
            data = _pread(w.fd, n, start) if n > 0 else b""
            waited = waits.sleep(SETTLE_S, whole=True)
            mono, real = _mono(), _real_ns()
            second = _fstat(w.fd)
            settled = (waited and second.st_size == first.st_size and second.st_mtime_ns == first.st_mtime_ns)
            if settled:
                break
    except Exception:  # noqa: BLE001 - the caller dates its delivery at the clear point
        return False
    w.offset = start + len(data)
    if not data:
        return True
    exact = settled and ours and not _stepped(w, mono, real)
    base = w.seq
    w.seq += len(data)
    cp_utc = _utc_of_ns(w.cp_real_ns)
    for i, signum in enumerate(data):
        told = _take_told(signum)
        if told is not None:
            arrival = told if told.seq is not None else replace(told, seq=base + i)
        elif i == len(data) - 1 and exact:
            date = mono - (real - first.st_mtime_ns) / 1e9
            if date < w.cp_mono:
                arrival = _Arrival(signum, w.cp_mono, cp_utc, STAMPED, base + i)
            elif date > taken:
                arrival = _Arrival(signum, taken, taken_utc, STAMPED, base + i)
            else:
                arrival = _Arrival(signum, date, _utc_of_ns(first.st_mtime_ns), STAMPED, base + i)
        else:
            arrival = _Arrival(signum, w.cp_mono, cp_utc, CLEAR_POINT, base + i)
        queue = _state.queues.get(signum)
        if queue is not None:
            queue.append(arrival)
            _state.version += 1
    return True


def _date(signum: int, taken: float, taken_utc: str) -> _Arrival:
    """The arrival of one delivery of ``signum``, taken by Python at ``taken``: a pass over the unread bytes, then, if
    no byte of this signal was read, up to ``SPIN_READS`` re-reads within ``SPIN_WINDOW_S`` (CPython sets the flag
    before it writes the byte). The earliest queued arrival of this signal is taken and the queue emptied (two bytes
    behind one handler run give the earlier date); else a date told for it; else the clear point, ``clear point`` when
    the file could not be read and ``not stamped`` otherwise. Never raises."""
    w, st = _wake, _state
    failed = w.busy
    try:
        if w.usable and not w.busy:
            w.busy = True
            try:
                waits = _Waits()
                failed = not _pass(w, waits, taken, taken_utc)
                for _ in range(SPIN_READS):
                    if failed or st.queues[signum] or not waits.sleep(SPIN_WINDOW_S / SPIN_READS):
                        break
                    if _fstat(w.fd).st_size > w.offset:
                        failed = not _pass(w, waits, taken, taken_utc)
            finally:
                w.busy = False
    except Exception:  # noqa: BLE001
        failed = True
    queue = st.queues[signum]
    if queue:
        earliest = min(queue, key=_order)
        queue.clear()
        st.version += 1
        return earliest
    told = _take_told(signum)
    if told is not None:
        return told
    dated_by = CLEAR_POINT if failed else NOT_STAMPED
    if w.cp_mono is None or w.cp_mono > taken:
        return _Arrival(signum, taken, taken_utc, dated_by)
    return _Arrival(signum, w.cp_mono, _utc_of_ns(w.cp_real_ns), dated_by)


def _arrivals(st: _State) -> list[_Arrival]:
    """Every dated arrival of a stop signal: each delivery's, the queued ones not yet taken, the told ones."""
    return [*st.dated, *st.queues[signal.SIGTERM], *st.queues[signal.SIGUSR1],
            *(a for a in st.told if a.signum in st.queues)]


def _tighten(st: _State, current: Stop) -> None:
    """The deadline: the least, over every dated arrival, of that arrival plus its own signal's budget; only ever
    lowered, and computed again if an arrival was added meanwhile (a handler that ran in between)."""
    while True:
        version = st.version
        least = min((a.monotonic + _BUDGET_S[_signal_name(a.signum)] for a in _arrivals(st)), default=math.inf)
        if least < current.deadline:
            current.deadline = least
        if st.version == version:
            return


def _record(st: _State, signum: int, arrival: _Arrival, taken: float, taken_utc: str) -> bool:
    """One delivery recorded and logged; True if it made the stop."""
    name = _signal_name(signum)
    entry = {"signal": name, "utc": arrival.utc, "taken_utc": taken_utc, "dated_by": arrival.dated_by}
    st.dated.append(arrival)
    st.version += 1
    current = st.stop
    first = current is None
    if first:
        earliest = min(_arrivals(st), key=_order)
        current = Stop(signal=_signal_name(earliest.signum), utc=earliest.utc, deadline=math.inf,
                       stage=WAY_OUT_STAGE if st.way_out else st.stage, deliveries=[entry],
                       interrupted_stage=st.stage, monotonic=earliest.monotonic)
        st.stop = current
    else:
        current.deliveries.append(entry)
    _tighten(st, current)
    form = ("stop: %s arrived %s (%s), taken %.3f s later, deadline in %.1f s" if arrival.dated_by in _DATED else
            "stop: %s arrived after %s (%s), taken %.3f s later, deadline in %.1f s")
    left = current.deadline - taken
    _quietly(lambda: log.warning(form, name, arrival.utc, arrival.dated_by, taken - arrival.monotonic, left))
    return first


def _drain(st: _State) -> bool:
    """Date and record every handler run not yet dated, a nested one's included; True if one of them made the
    stop."""
    first = False
    while st.pending:
        st.handling = True
        try:
            while st.pending:
                signum, taken, taken_utc = st.pending.pop(0)
                first = _record(st, signum, _date(signum, taken, taken_utc), taken, taken_utc) or first
        finally:
            st.handling = False
    return first


def _handle(signum: int, frame: Any) -> None:
    _wake.passes += 1
    taken, taken_utc = _mono(), _utc_now()
    st = _state
    st.pending.append((int(signum), taken, taken_utc))
    if st.handling:
        return                              # a handler's run is under way: it dates and records this one too
    first = _drain(st)
    if not first or st.way_out:
        return
    st.handling = True                      # the clear point stays put while the hooks run
    try:
        for hook in list(st.hooks):
            try:
                hook()
            except Exception as exc:  # noqa: BLE001 - a hook's failure must not stop the others or the raise
                _quietly(lambda: log.warning("stop: quiesce hook %r failed: %s: %s", hook, type(exc).__name__, exc,
                                             exc_info=True))
    finally:
        st.handling = False
    _drain(st)
    st.raised = True
    raise SystemExit(_EXIT[st.stop.signal])


def _arrival(signum: int, monotonic: float, utc: str, dated_by: str = HELD, seq: int | None = None) -> None:
    """The guard's hold tells the stop, just before it delivers a signal again at its lift (or unmasks one pending in
    the kernel), that signal's arrival as dated (``time.monotonic``, UTC, ``dated_by``, and its byte's place when it had
    one): the next byte of that number is the redelivery's, and takes this date, never its own mtime. Told dates are
    kept per delivery, in the order told, so a different signal handled in between leaves them in place (HF-059)."""
    _state.told.append(_Arrival(int(signum), float(monotonic), str(utc), str(dated_by), seq))
    _state.version += 1


def _held_arrival(signum: int) -> tuple[float, str, str, int | None]:
    """The guard's recorder, during a hold, dates a signal it took through the same pass as the handler: (monotonic,
    UTC, dated_by, its byte's place). A stamped byte is ``held``; a pass that could not stamp gives its own early
    value (``clear point`` or ``not stamped``). Never raises."""
    _wake.passes += 1
    taken, taken_utc = _mono(), _utc_now()
    arrival = _date(int(signum), taken, taken_utc)
    return (arrival.monotonic, arrival.utc, HELD if arrival.dated_by == STAMPED else arrival.dated_by, arrival.seq)


_handle.arrival = _arrival  # type: ignore[attr-defined]  # what the guard's hold calls before a held delivery
_handle.held_arrival = _held_arrival  # type: ignore[attr-defined]  # what the guard's recorder calls to date one


def install() -> Callable[[], None]:
    """Install the TERM and USR1 handlers and return the function that puts the previous ones back. The first install
    in the main thread makes the arrival file; every install sets it as the wakeup descriptor and sets the clear point.
    A file that cannot be used is reported once, ``stop: signal arrival not stamped (<reason>)``, and the run goes on
    with every signal dated at the clear point. The restore puts the previous wakeup descriptor back only if the slot
    still holds ours, and leaves the file open. Outside the main thread, where Python allows no handler, nothing changes
    and the returned function does nothing. The restore leaves the recorded stop alone: ``run_main`` reads it after
    ``main`` has restored the handlers."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    w = _wake
    if not w.made:
        w.made = True
        _make_file(w)
    restore_slot = _claim_slot(w)
    if not w.usable and not w.warned:
        w.warned = True
        _quietly(lambda: log.warning("stop: signal arrival not stamped (%s)", w.reason))
    _set_clear_point(w)
    previous = {s: signal.signal(s, _handle) for s in (signal.SIGTERM, signal.SIGUSR1)}

    def restore() -> None:
        for s, handler in previous.items():
            signal.signal(s, signal.SIG_DFL if handler is None else handler)
        restore_slot()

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
    up still ends the run at bbsim's next checkpoint. Runs no quiesce hook. First it moves the clear point (one
    ``fstat`` of the arrival file, HF-059), never raising an error of its own."""
    try:
        _note_clear()
    except Exception:  # noqa: BLE001
        pass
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
    """Forget the stop, the stage, the way out, every hook and every dated or told arrival: for tests, and for a second
    ``main`` in one process. The handlers and the arrival file stay as they are."""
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
