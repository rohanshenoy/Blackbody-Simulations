"""The solve record's checkpoint: a completed solve kept recoverable without a second solve (OR-058, HF-059).

A run that solved writes two published files into its job, each through ``publish_bytes`` (a unique temporary file,
fsynced, linked to its name without replacing anything, then the directory fsynced; a reader takes only the fixed
names):

- ``solved.json`` (``RECEIPT_NAME``, schema ``SCHEMA``), the receipt: the solve's save returned True, with the solve's
  provenance. The runner writes it once the save returns.
- ``solve_checkpoint.json`` (``SEAL_NAME``, schema ``SEAL_SCHEMA``), the seal: the last act of ``make_checkpoint``,
  which copies the ``.aedt`` and its whole ``.aedtresults`` into ``<job>/checkpoint/`` (``CHECKPOINT_DIR``) while AEDT
  stays open, under the consistency barrier B1 to B6. The seal binds the receipt's sha256 and the complete inventory
  of the copy: every directory, and every regular file's relative path, size and sha256.

A receipt alone attests only that the save returned True. A solve is a recovery source only through
``read_source_evidence`` and ``verify_tree`` (together ``verify_source``): the receipt and its seal read once,
bound to each other, the checkpoint matching the seal file for file, and no stop recorded in stage ``checkpoint``
(OR-058). Its launch lease must be released and match the solving launch (``source_lease_problems``; HF-058(2)). None of
these reads, stats or lists ``<job>/project/``: extraction has since written there, and the source's working project
may be made unreadable during a re-extraction. Only ``make_checkpoint``, at solve time, reads it.

A passed run's copy is removed by ``delete_checkpoint``: the seal first, then the copy, beneath the job directory
without following a link, never raising. The receipt and the original project and results stay (OR-055).

A re-extraction's record and source are checked against the plan task before anything is reserved, copied or
started: ``record_problems`` (the record fits the task) and ``source_problems`` (the job is the task's sealed source,
in its folder under the plan's jobs root, its lease released). Neither reads the source's ``project/``.

This module imports neither AEDT nor PyAEDT, and the licence guard, the planner and the config only inside
``source_lease_problems``, ``record_problems`` and ``source_problems``, so the assembler's standard-library
``--verify`` path does not load them.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bbsim import stop

log = logging.getLogger("bbsim.solve_record")

SCHEMA = "bbsim-solve-record/1"                   # solved.json, the receipt (OR-058)
SEAL_SCHEMA = "bbsim-solve-checkpoint/1"          # solve_checkpoint.json, the seal (OR-058)
RECEIPT_NAME = "solved.json"
SEAL_NAME = "solve_checkpoint.json"
CHECKPOINT_DIR = "checkpoint"
RECEIPT_COPY_NAME = "source_solve_record.json"    # a re-extraction's in-job copy of its source's receipt
SEAL_COPY_NAME = "source_solve_checkpoint.json"   # and of its seal
START_NAME = "start.json"                         # a plan run's start record, beside its receipt
STOPPED_NAME = "stopped.json"
CHECKPOINT_STAGE = "checkpoint"                   # a stop recorded in this stage leaves no trusted recovery
DELETE_STAGE = "delete on pass"                   # the array task's delete, inside its way out (never "checkpoint")

QUIET_S = 10.0              # B2: the inventory must stay unchanged this long (starting value, to be measured)
WAIT_S = 120.0              # B2: no quiet interval by then refuses the checkpoint
WALK_INTERVAL_S = 2.0       # B2: a walk of the working project every this many seconds
SMALL_FILE_BYTES = 1 << 20  # B6: the .aedt and every results file under this are hashed again (late index writes)
CHUNK_BYTES = 1 << 20

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
# O_NONBLOCK: an entry replaced by a FIFO after the walk opens at once and is refused, rather than blocking the open.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC
_HEX = frozenset("0123456789abcdef")


class SolveRecordError(RuntimeError):
    """A solve record's evidence cannot be written or used."""


class PublishError(SolveRecordError):
    """A receipt or seal was not published: an existing name, or an I/O error."""


class CopyError(SolveRecordError):
    """``copy_tree`` met a source entry other than the one its inventory recorded."""


class CheckpointError(SolveRecordError):
    """The barrier refused the checkpoint at ``step`` (B1 to B6). Nothing is removed: the solve, any partial copy and
    any published file stay as evidence, and there is no retry (the run fails before extraction)."""

    def __init__(self, step: str, message: str):
        super().__init__(f"checkpoint refused at {step}: {message}")
        self.step = step


class RecoveryRefused(SolveRecordError):
    """A source's evidence does not make it a trusted recovery source."""


@dataclass(frozen=True)
class Entry:
    """One inventory entry as lstat or fstat gives it; ``kind`` is ``file``, ``dir`` or ``other``.

    ``atime_ns`` and ``mode`` are carried for the copy, which gives each copied file and directory its source's times
    and permission bits as the legacy staging did (``shutil.copy2``); they take no part in comparing entries (a read
    moves the access time, and a mode change moves ``ctime_ns``), and no seal binds them. Both are required, so no
    entry can carry a default that would copy as mode 000 dated 1970 (OR-058)."""

    kind: str
    size: int
    mtime_ns: int
    ctime_ns: int
    dev: int
    ino: int
    nlink: int
    atime_ns: int = field(compare=False)
    mode: int = field(compare=False)

    @classmethod
    def of(cls, st: os.stat_result) -> Entry:
        kind = "dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode) else "other"
        return cls(kind, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino, st.st_nlink,
                   st.st_atime_ns, stat.S_IMODE(st.st_mode))


@dataclass(frozen=True)
class Checkpoint:
    """A sealed checkpoint, as ``make_checkpoint`` made it."""

    job_root: Path
    checkpoint: Path
    seal_path: Path
    seal_sha256: str
    receipt_sha256: str
    inventory_sha256: str
    aedt_sha256: str
    files: int
    bytes: int
    waited_s: float
    seconds: float


@dataclass(frozen=True)
class VerifiedTree:
    """A tree that matched its seal: ``inventory_sha256`` is the seal's, now true of ``root``."""

    root: Path
    files: int
    bytes: int
    inventory_sha256: str


@dataclass(frozen=True)
class SourceEvidence:
    """A source job's receipt and seal, each read once: the exact bytes, their sha256 and the parsed object, and its
    ``stopped.json`` (None without one). ``tree`` is the checkpoint's verification, once made (``verify_source``)."""

    job_root: Path
    receipt_bytes: bytes
    receipt_sha256: str
    receipt: dict
    seal_bytes: bytes
    seal_sha256: str
    seal: dict
    stopped: dict | None
    tree: VerifiedTree | None = None


@dataclass(frozen=True)
class DeleteOutcome:
    """``deleted``: the seal and the copy are gone. ``leftovers``: what a refusal, a failure or a stop left in place.
    ``reason``: why nothing, or not everything, was removed (None for a job with no checkpoint)."""

    deleted: bool
    leftovers: tuple[str, ...] = ()
    reason: str | None = None


# --- publication (OR-058) -------------------------------------------------------------------------------------------

def _json_default(obj: Any) -> Any:
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, tuple)):
        return list(obj)
    if hasattr(obj, "tolist"):          # numpy scalars and arrays, as the manifest writes them
        return obj.tolist()
    raise TypeError(f"{type(obj).__name__} is not JSON serializable")


def plain_data(value: Any) -> Any:
    """``value`` as plain data, read and never written: a Mapping becomes a dict and a list, tuple or set a list, item
    by item; str, int, float, bool and None are kept, as their plain types; anything else becomes what the manifest's
    writer makes of it (a path's text, a numpy value's ``tolist()``, else ``str()``), so the record's JSON equals the
    manifest's. For the values the solve record takes from AEDT: PyAEDT 1.7.0's mesh settings are ``MeshProps``, dicts
    that hold the live app, which a deep copy cannot copy and rebuilds through an AEDT update. Here nothing is
    deep-copied, nothing assigned and no AEDT call made (OR-058)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int.__int__(value)
    if isinstance(value, float):
        return float.__float__(value)
    if isinstance(value, Mapping):
        return {_plain_key(key): plain_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain_data(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "tolist"):        # numpy scalars and arrays, as the manifest writes them
        return plain_data(value.tolist())
    return str(value)


def _plain_key(key: Any) -> Any:
    """A Mapping's key as ``plain_data`` keeps it: the JSON key types as their plain types, anything else its str()."""
    if key is None or isinstance(key, (str, int, float)):
        return plain_data(key)
    return str(key)


def json_bytes(data: Any) -> bytes:
    """The bytes a receipt or seal is published as: JSON, indented, keys sorted, with a final newline."""
    return (json.dumps(data, indent=2, sort_keys=True, default=_json_default) + "\n").encode("utf-8")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def fsync_file(path: str | os.PathLike) -> None:
    """fsync a regular file by its path, opened read-only without following a link at its last component."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_directory(path: str | os.PathLike) -> None:
    """fsync a directory, which makes the names created, linked or removed in it durable."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_files(paths: Sequence[str | os.PathLike]) -> None:
    """fsync each file of ``paths`` in order, then each of their directories once, in the order first named: data
    before names, for files written by replacement without an fsync (an array task's pass evidence before its
    checkpoint is deleted, OR-058). Raises OSError."""
    parents: list[Path] = []
    for path in paths:
        path = Path(path)
        fsync_file(path)
        if path.parent not in parents:
            parents.append(path.parent)
    for parent in parents:
        fsync_directory(parent)


def publish_bytes(path: str | os.PathLike, data: bytes, *, on_published: Callable[[], None] | None = None) -> str:
    """Publish ``data`` at ``path`` exclusively and durably; returns its sha256 (OR-058).

    The steps, each observable: a unique temporary file beside ``path`` (``.<name>.<8 hex>.tmp``, a name no reader
    takes) is written whole, flushed and fsynced; it is linked to ``path`` (``os.link``, which never replaces an
    existing name); the temporary name is removed; the parent directory is fsynced (``fsync_directory``); then
    ``on_published`` runs, before anything else, for the caller's next step (the runner marks its next stage there).

    Before the link nothing is published, and the temporary file is removed on any error. From the link on, the file
    is whole and visible: a later failure, the parent's fsync included, raises without removing it, so a kill there
    leaves a whole file under its name (a storage crash before the parent's fsync can still lose the name, which a
    reader then finds missing: it fails closed). ``PublishError`` for an existing ``path`` or any OSError."""
    path = Path(path)
    data = bytes(data)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    linked = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC, 0o644)
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, path)
        except FileExistsError as exc:
            raise PublishError(f"{path} exists: a published receipt or seal is never replaced") from exc
        linked = True
        os.unlink(tmp)
        fsync_directory(path.parent)
    except OSError as exc:
        state = "is published, but its directory could not be made durable" if linked else "could not be published"
        raise PublishError(f"{path} {state}: {exc}") from exc
    finally:
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    if on_published is not None:
        on_published()
    return hashlib.sha256(data).hexdigest()


def publish_json(path: str | os.PathLike, data: Any, *, on_published: Callable[[], None] | None = None) -> str:
    """``publish_bytes`` of ``json_bytes(data)``: the receipt (the runner) and the seal (``make_checkpoint``)."""
    return publish_bytes(path, json_bytes(data), on_published=on_published)


# --- walking, copying and hashing beneath a directory, no link followed ---------------------------------------------

def walk(base: str | os.PathLike, tops: Sequence[str] | None = None) -> tuple[dict[str, Entry], list[str]]:
    """Every entry beneath ``base`` (or beneath its entries ``tops`` only), by lstat, no link followed: {relative
    path, '/'-separated: Entry} and the problems met (a symlink, an entry neither a directory nor a regular file, a
    missing top, a directory replaced while walked). An entry gone between its listing and its lstat is left out: the
    next walk shows the change. Raises OSError when ``base`` cannot be opened as a directory without following a link
    at its last component."""
    entries: dict[str, Entry] = {}
    problems: list[str] = []
    fd = os.open(base, _DIR_FLAGS)
    try:
        if tops is None:
            _walk_dir(fd, "", entries, problems)
        else:
            for top in tops:
                _walk_entry(fd, top, top, entries, problems, top=True)
    finally:
        os.close(fd)
    return entries, problems


def _walk_dir(dfd: int, prefix: str, entries: dict, problems: list) -> None:
    for name in sorted(os.listdir(dfd)):
        _walk_entry(dfd, name, f"{prefix}/{name}" if prefix else name, entries, problems)


def _walk_entry(dfd: int, name: str, rel: str, entries: dict, problems: list, *, top: bool = False) -> None:
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        if top:
            problems.append(f"{rel} is missing")
        return
    if stat.S_ISLNK(st.st_mode):
        problems.append(f"{rel} is a symlink")
        return
    if stat.S_ISREG(st.st_mode):
        entries[rel] = Entry.of(st)
        return
    if not stat.S_ISDIR(st.st_mode):
        problems.append(f"{rel} is not a directory or regular file")
        return
    try:
        sub = os.open(name, _DIR_FLAGS, dir_fd=dfd)
    except FileNotFoundError:
        return
    except OSError as exc:
        problems.append(f"{rel} cannot be opened as a directory without following a link: {exc}")
        return
    try:
        opened = os.fstat(sub)
        if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
            problems.append(f"{rel} was replaced while it was walked")
            return
        entries[rel] = Entry.of(st)
        _walk_dir(sub, rel, entries, problems)
    finally:
        os.close(sub)


def _open_beneath(base_fd: int, rel: str, flags: int) -> int:
    """Open ``rel`` beneath the open directory ``base_fd``, no link followed at any component."""
    parts = rel.split("/")
    opened: list[int] = []
    fd = base_fd
    try:
        for part in parts[:-1]:
            fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            opened.append(fd)
        return os.open(parts[-1], flags, dir_fd=fd)
    finally:
        for fd in opened:
            os.close(fd)


def _hash_beneath(base_fd: int, rel: str) -> tuple[int, str]:
    """(bytes, sha256) of the regular file ``rel`` beneath ``base_fd``. OSError, or ValueError for a non-regular
    file."""
    fd = _open_beneath(base_fd, rel, _READ_FLAGS)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{rel} is not a regular file")
        digest, n = hashlib.sha256(), 0
        while chunk := os.read(fd, CHUNK_BYTES):
            digest.update(chunk)
            n += len(chunk)
        return n, digest.hexdigest()
    finally:
        os.close(fd)


def _drop_cache(fd: int) -> bool:
    """Drop a written, fsynced file's cached pages where the platform can (Linux), so a later read goes to the file
    system; False where it cannot (macOS has no ``posix_fadvise``)."""
    advise = getattr(os, "posix_fadvise", None)
    if advise is None:
        return False
    try:
        advise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        return False
    return True


def _what_changed(before: Entry, after: Entry) -> str:
    names = [f for f in ("kind", "size", "mtime_ns", "ctime_ns", "dev", "ino", "nlink")
             if getattr(before, f) != getattr(after, f)]
    return ", ".join(f"{f} {getattr(before, f)} -> {getattr(after, f)}" for f in names) or "unchanged"


def copy_tree(src: str | os.PathLike, dst: str | os.PathLike,
              inventory: Mapping[str, Entry]) -> dict[str, tuple[int, str]]:
    """Copy the entries of ``inventory`` (``walk``'s, relative to ``src``) into the existing directory ``dst``, reading
    each source file once and hashing it as it is copied; returns {relative path: (bytes, sha256)} of every file.

    Each source directory and file is opened beneath ``src`` without following a link, and must be the entry the
    inventory recorded: a directory its device and inode; a file all of its metadata (kind, size, times, device,
    inode, link count), checked on the open file before its first byte is read and again after its last, with
    exactly its recorded size read. Every destination entry is created new (``mkdir``, ``O_EXCL``), so nothing is
    shared with the source or overwritten, and each file and directory written is fsynced, ``dst`` last. Each copied
    file, and each directory once its children are in, gets the access and modification times (to the nanosecond)
    and the permission bits the inventory recorded for its source, through its own descriptor, as the legacy staging's
    ``shutil.copy2`` did; ``dst`` itself keeps its own. The seal binds neither (OR-058).

    Each copied file's cached pages are then dropped where the platform can (``posix_fadvise(POSIX_FADV_DONTNEED)``,
    Linux), so a read-back asks the file system again; where it cannot (macOS), or where a client keeps its cache
    anyway, a read-back may be served from the page cache and so checks the bytes this copier wrote, not the
    server's. Raises ``CopyError``; nothing written is removed."""
    children: dict[str, list[str]] = {}
    for rel in inventory:
        parent, _, name = rel.rpartition("/")
        children.setdefault(parent, []).append(name)
    copied: dict[str, tuple[int, str]] = {}
    try:
        sfd = os.open(src, _DIR_FLAGS)
    except OSError as exc:
        raise CopyError(f"{src} cannot be opened without following a link: {exc}") from exc
    try:
        dfd = os.open(dst, _DIR_FLAGS)
        try:
            _copy_dir(sfd, dfd, "", inventory, children, copied)
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        os.close(sfd)
    return copied


def _copy_dir(sfd: int, dfd: int, prefix: str, inventory: Mapping[str, Entry], children: dict,
              copied: dict) -> None:
    for name in sorted(children.get(prefix, ())):
        rel = f"{prefix}/{name}" if prefix else name
        entry = inventory[rel]
        if entry.kind != "dir":
            copied[rel] = _copy_file(sfd, dfd, name, rel, entry)
            continue
        try:
            sub = os.open(name, _DIR_FLAGS, dir_fd=sfd)
        except OSError as exc:
            raise CopyError(f"{rel} cannot be opened as a directory without following a link: {exc}") from exc
        try:
            opened = os.fstat(sub)
            if (opened.st_dev, opened.st_ino) != (entry.dev, entry.ino):
                raise CopyError(f"{rel} was replaced since the walk")
            os.mkdir(name, 0o755, dir_fd=dfd)
            made = os.open(name, _DIR_FLAGS, dir_fd=dfd)
            try:
                _copy_dir(sub, made, rel, inventory, children, copied)
                _keep_times_and_mode(made, entry)       # once its children are in (a read-only one stays fillable)
                os.fsync(made)
            finally:
                os.close(made)
        finally:
            os.close(sub)


def _copy_file(sfd: int, dfd: int, name: str, rel: str, entry: Entry) -> tuple[int, str]:
    try:
        src = os.open(name, _READ_FLAGS, dir_fd=sfd)
    except OSError as exc:
        raise CopyError(f"{rel} cannot be opened without following a link: {exc}") from exc
    try:
        before = Entry.of(os.fstat(src))
        if before != entry:
            raise CopyError(f"{rel} changed or was replaced since the walk ({_what_changed(entry, before)})")
        dst = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC, 0o644, dir_fd=dfd)
        try:
            digest, n = hashlib.sha256(), 0
            while chunk := os.read(src, CHUNK_BYTES):
                digest.update(chunk)
                _write_all(dst, chunk)
                n += len(chunk)
            after = Entry.of(os.fstat(src))
            if after != entry:
                raise CopyError(f"{rel} changed while it was read ({_what_changed(entry, after)})")
            if n != entry.size:
                raise CopyError(f"{rel}: {n} bytes read, {entry.size} recorded")
            _keep_times_and_mode(dst, entry)
            os.fsync(dst)
            _drop_cache(dst)
        finally:
            os.close(dst)
    finally:
        os.close(src)
    return n, digest.hexdigest()


def _keep_times_and_mode(fd: int, entry: Entry) -> None:
    """The copied entry open at ``fd`` gets its source's access and modification times and permission bits, as the
    inventory recorded them; through the descriptor, so no name is looked up and no link followed."""
    os.utime(fd, ns=(entry.atime_ns, entry.mtime_ns))
    os.fchmod(fd, entry.mode)


def _structure_problems(found: Mapping[str, Entry], expected: Mapping[str, str]) -> list[str]:
    """Missing, extra and wrong-kind entries of ``found`` against ``expected`` {relative path: kind}."""
    problems = [f"{rel} is missing" for rel in sorted(set(expected) - set(found))]
    problems += [f"{rel} is extra" for rel in sorted(set(found) - set(expected))]
    problems += [f"{rel} is a {found[rel].kind}, not a {kind}" for rel, kind in sorted(expected.items())
                 if rel in found and found[rel].kind != kind]
    return problems


def _summary(items: Sequence[str], limit: int = 8) -> str:
    more = len(items) - limit
    return "; ".join(items[:limit]) + (f"; and {more} more" if more > 0 else "")


# --- the checkpoint: the barrier B1 to B6 (OR-058, HF-059) -------------------------------------------------------

def _source_changes(before: Mapping[str, Entry], after: Mapping[str, Entry]) -> list[str]:
    """Every difference between two walks of the working project: entries that appeared, disappeared or changed in
    any recorded field (kind, size, times, device, inode, link count; directories included)."""
    changes = []
    for rel in sorted(set(before) | set(after)):
        old, new = before.get(rel), after.get(rel)
        if old is None:
            changes.append(f"{rel} appeared")
        elif new is None:
            changes.append(f"{rel} disappeared")
        elif old != new:
            changes.append(f"{rel} changed ({_what_changed(old, new)})")
    return changes


def _source_walk(project_dir: Path, tops: tuple[str, str], step: str) -> dict[str, Entry]:
    try:
        entries, problems = walk(project_dir, tops)
    except OSError as exc:
        raise CheckpointError(step, f"{project_dir} cannot be walked without following a link: {exc}") from exc
    aedt, results = tops
    if aedt in entries and entries[aedt].kind != "file":
        problems.append(f"{aedt} is not a regular file")
    if results in entries and entries[results].kind != "dir":
        problems.append(f"{results} is not a directory")
    if problems:
        raise CheckpointError(step, f"{project_dir}: {_summary(problems)}")
    return entries


def _path_lines(before: Mapping[str, Entry], after: Mapping[str, Entry]) -> list[tuple[str, str, str]]:
    """Every path added, removed or changed between two walks, as (path, verb, detail): an added entry's kind and size,
    a removed one's former kind and size, a changed one's fields as ``_what_changed`` names them."""
    lines = []
    for rel in sorted(set(before) | set(after)):
        old, new = before.get(rel), after.get(rel)
        if old is None:
            lines.append((rel, "added", f" ({new.kind}, {new.size} bytes)"))
        elif new is None:
            lines.append((rel, "removed", f" (was {old.kind}, {old.size} bytes)"))
        elif old != new:
            lines.append((rel, "changed", f": {_what_changed(old, new)}"))
    return lines


def _log_walk(number: int, utc: str, seconds: float, inventory: Mapping[str, Entry]) -> None:
    files = [e for e in inventory.values() if e.kind == "file"]
    log.info("checkpoint: walk %d at %s (+%.3f s since the barrier began): %d entries (%d files, %d directories), "
             "%d bytes in files", number, utc, seconds, len(inventory), len(files),
             sum(1 for e in inventory.values() if e.kind == "dir"), sum(e.size for e in files))


def _quiet_inventory(project_dir: Path, tops: tuple[str, str], *, quiet_s: float, wait_s: float, interval_s: float,
                     clock: Callable[[], float], sleep: Callable[[float], None], began: float
                     ) -> tuple[dict[str, Entry], float, int]:
    """B2: walk the ``.aedt`` and its results every ``interval_s`` until the inventory has stayed unchanged for
    ``quiet_s`` (restarted by each change seen), on the monotonic ``clock``; refuse when that has not happened by
    ``wait_s``. Returns (the quiet inventory, the seconds waited, the walks made).

    Quiet is never declared from one walk: the span runs from the end of the walk that set the inventory (the first,
    or the last that saw a change) to the start of the latest walk that agreed with it, so a slow walk adds nothing
    of its own duration, and at least two walks are compared.

    Every inventory taken is logged, the post-save measurement of the rounds that prove the barrier (OR-058): one line
    per walk with its UTC time, the seconds since ``began`` (the barrier's start, ``make_checkpoint``'s, the one
    origin of every time this wait logs and returns), its entry count and its byte total; then, for a walk that saw a
    change, one line per path added, removed or changed since the walk before, naming the changed fields, with no
    cap."""
    log.info("checkpoint: waiting until %s and %s in %s are quiet for %g s (a walk every %g s, at most %g s)",
             tops[0], tops[1], project_dir, quiet_s, interval_s, wait_s)
    utc, first = _utc_now(), clock()
    inventory = _source_walk(project_dir, tops, "B2")
    walks, since = 1, clock()
    _log_walk(walks, utc, first - began, inventory)
    while True:
        if clock() - began >= wait_s:
            raise CheckpointError("B2", f"{project_dir} was not quiet for {quiet_s:g} s within {wait_s:g} s "
                                        f"({walks} walks); the solve and its results are kept")
        sleep(interval_s)
        utc, begin = _utc_now(), clock()
        current = _source_walk(project_dir, tops, "B2")
        walks += 1
        _log_walk(walks, utc, begin - began, current)
        changes = _path_lines(inventory, current)
        if changes:
            for rel, verb, detail in changes:
                log.info("checkpoint: walk %d: %s %s%s", walks, rel, verb, detail)
            since = clock()
            log.info("checkpoint: %s changed at +%.1f s (%s); the %g s quiet interval restarts", project_dir,
                     since - began, _summary(_source_changes(inventory, current)), quiet_s)
            inventory = current
            continue
        if begin - since >= quiet_s:
            waited = clock() - began
            log.info("checkpoint: %s quiet for %.1f s after %.1f s of waiting (%d walks)", project_dir,
                     begin - since, waited, walks)
            return inventory, waited, walks


def _read_back(checkpoint: Path, inventory: Mapping[str, Entry], copied: Mapping[str, tuple[int, str]]) -> None:
    """B5: the checkpoint's own walk has the source inventory's entries and kinds, every file private (one link, a
    device and inode no source entry has), and every file read again has the size and sha256 the copier hashed."""
    try:
        found, problems = walk(checkpoint)
    except OSError as exc:
        raise CheckpointError("B5", f"{checkpoint} cannot be walked without following a link: {exc}") from exc
    problems += _structure_problems(found, {rel: e.kind for rel, e in inventory.items()})
    source = {(e.dev, e.ino) for e in inventory.values()}
    for rel, entry in sorted(found.items()):
        if entry.kind != "file":
            continue
        if entry.nlink != 1:
            problems.append(f"{rel} has {entry.nlink} links: not a private copy")
        if (entry.dev, entry.ino) in source:
            problems.append(f"{rel} shares its device and inode with the working project")
        if rel in copied and entry.size != copied[rel][0]:
            problems.append(f"{rel}: {entry.size} bytes, {copied[rel][0]} copied")
    if problems:
        raise CheckpointError("B5", f"{checkpoint}: {_summary(problems)}")
    fd = os.open(checkpoint, _DIR_FLAGS)
    try:
        for rel, expected in sorted(copied.items()):
            try:
                got = _hash_beneath(fd, rel)
            except (OSError, ValueError) as exc:
                problems.append(f"{rel} cannot be read back: {exc}")
                continue
            if got != expected:
                problems.append(f"{rel} read back as {got[0]} bytes, sha256 {got[1]}; copied {expected[0]} bytes, "
                                f"sha256 {expected[1]}")
    finally:
        os.close(fd)
    if problems:
        raise CheckpointError("B5", f"{checkpoint}: {_summary(problems)}")


def _rehash_small(project_dir: Path, aedt: str, copied: Mapping[str, tuple[int, str]]) -> int:
    """B6's byte check beside the stat comparison: the source ``.aedt`` and every results file under
    ``SMALL_FILE_BYTES`` (the ``.asol`` and ``.asol_priv`` indexes, where a late write was seen) hashed again and
    compared with the copy. Returns how many were hashed."""
    problems, count = [], 0
    fd = os.open(project_dir, _DIR_FLAGS)
    try:
        for rel, expected in sorted(copied.items()):
            if rel != aedt and expected[0] >= SMALL_FILE_BYTES:
                continue
            count += 1
            try:
                got = _hash_beneath(fd, rel)
            except (OSError, ValueError) as exc:
                problems.append(f"{rel} cannot be read again: {exc}")
                continue
            if got != expected:
                problems.append(f"{rel} changed since it was copied ({got[0]} bytes, sha256 {got[1]}; copied "
                                f"{expected[0]} bytes, sha256 {expected[1]})")
    finally:
        os.close(fd)
    if problems:
        raise CheckpointError("B6", f"{project_dir}: {_summary(problems)}")
    return count


def inventory_digest(directories: Sequence[str], files: Sequence[Mapping[str, Any]]) -> str:
    """The sha256 of a seal's inventory: its canonical JSON {directories, files} (keys sorted, compact)."""
    canonical = json.dumps({"directories": list(directories), "files": [dict(f) for f in files]}, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_regular_at(dfd: int, name: str, where: Path) -> bytes | None:
    """The bytes of the regular file ``name`` beneath the open directory ``dfd``, None when absent. ValueError for a
    symlink or a non-regular file; OSError as raised."""
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"{where / name} is a symlink: evidence is read only from the job's own files")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{where / name} is not a regular file")
    fd = os.open(name, _READ_FLAGS, dir_fd=dfd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{where / name} is not a regular file")
        chunks = []
        while chunk := os.read(fd, CHUNK_BYTES):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _receipt_problems(receipt: Any) -> list[str]:
    if not isinstance(receipt, dict):
        return [f"{RECEIPT_NAME} is not a JSON object"]
    problems = []
    if receipt.get("schema") != SCHEMA:
        problems.append(f"{RECEIPT_NAME}'s schema is {receipt.get('schema')!r}, not {SCHEMA}")
    block = receipt.get("checkpoint")
    seal = block.get("seal") if isinstance(block, dict) else None
    if seal != SEAL_NAME:
        problems.append(f"{RECEIPT_NAME} names its seal {seal!r}, not the fixed job-relative {SEAL_NAME}")
    return problems


def make_checkpoint(job_root: str | os.PathLike, job_project: str | os.PathLike, *, quiet_s: float = QUIET_S,
                    wait_s: float = WAIT_S, interval_s: float = WALK_INTERVAL_S,
                    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                    on_sealed: Callable[[], None] | None = None) -> Checkpoint:
    """Copy the solved ``job_project`` (``<job>/project/<name>.aedt``) and its whole ``<name>.aedtresults`` into
    ``<job>/checkpoint/`` under the consistency barrier, and seal it (HF-059, OR-058).

    - B1: ``<job>/solved.json`` is published (a regular file, schema ``SCHEMA``, naming ``SEAL_NAME``); its exact bytes
      are hashed. The caller runs this only once the solve ended, its variations were checked, its save returned True
      and the receipt was published, with stops enabled.
    - B2: the two items (never the project's lock, autosave or ``.pyaedt`` folder) are walked by lstat every
      ``interval_s`` until unchanged for ``quiet_s``, refused when not by ``wait_s``; a link, an entry other than a
      directory or regular file, a missing item or a project outside ``<job>/project/`` is refused.
    - B3: ``<job>/checkpoint/`` is created exclusively (an existing checkpoint or seal is refused and kept: no retry,
      no removal) and filled by ``copy_tree``; the files and directories written and the job directory are fsynced.
    - B4: the working project is walked again and must equal B2's inventory, field for field.
    - B5: ``_read_back``: the checkpoint's entries and kinds equal B2's, its files are private (one link, no source
      inode), and every file read again has the size and sha256 the copier hashed.
    - B6: B4 again after the read-back; then the ``.aedt`` and every results file under ``SMALL_FILE_BYTES`` hashed
      again; then the seal (``SEAL_SCHEMA``) binding the receipt's sha256 and the sorted inventory is published with
      ``publish_bytes`` (``on_sealed`` runs right after the parent's fsync, where the runner marks its next stage),
      and ``checkpoint ready`` is logged.

    Any refusal raises ``CheckpointError`` naming its step; nothing is removed or retried, and the run fails before
    extraction: a solve without a trusted checkpoint is never extracted from. Stops stay enabled throughout and make
    no AEDT call. ``quiet_s``, ``wait_s`` and ``interval_s`` are starting values, to be measured on the cluster;
    ``clock`` and ``sleep`` are injectable for tests."""
    start = clock()
    job = Path(job_root)
    job_project = Path(job_project)
    project_dir = job / "project"
    aedt = job_project.name
    if os.path.abspath(job_project.parent) != os.path.abspath(project_dir) or not aedt.endswith(".aedt") \
            or len(aedt) <= len(".aedt"):
        raise CheckpointError("B2", f"{job_project} is not a project directly in {project_dir}: the checkpoint "
                                    "copies only <job>/project/<name>.aedt and its results")
    results = aedt[:-len(".aedt")] + ".aedtresults"
    tops = (aedt, results)
    try:
        jfd = os.open(job, _DIR_FLAGS)
    except OSError as exc:
        raise CheckpointError("B1", f"{job} cannot be opened without following a link: {exc}") from exc
    try:
        try:
            receipt_bytes = _read_regular_at(jfd, RECEIPT_NAME, job)
        except (OSError, ValueError) as exc:
            raise CheckpointError("B1", f"{job / RECEIPT_NAME} cannot be read: {exc}") from exc
        if receipt_bytes is None:
            raise CheckpointError("B1", f"no {RECEIPT_NAME} in {job}: the receipt is published before the checkpoint")
        try:
            receipt = json.loads(receipt_bytes)
        except ValueError as exc:
            raise CheckpointError("B1", f"{job / RECEIPT_NAME} is not JSON: {exc}") from exc
        problems = _receipt_problems(receipt)
        if problems:
            raise CheckpointError("B1", "; ".join(problems))
        for name in (CHECKPOINT_DIR, SEAL_NAME):
            try:
                os.stat(name, dir_fd=jfd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise CheckpointError("B3", f"{job / name} exists: an earlier checkpoint or seal is never removed or "
                                        "replaced, and is kept as evidence (no retry)")
    finally:
        os.close(jfd)
    receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()

    inventory, waited, walks = _quiet_inventory(project_dir, tops, quiet_s=quiet_s, wait_s=wait_s,
                                                interval_s=interval_s, clock=clock, sleep=sleep, began=start)
    checkpoint = job / CHECKPOINT_DIR
    files = sum(1 for e in inventory.values() if e.kind == "file")
    size = sum(e.size for e in inventory.values() if e.kind == "file")
    log.info("checkpoint: copying %d files (%d bytes) into %s", files, size, checkpoint)
    copy_start = clock()
    try:
        os.mkdir(checkpoint, 0o755)
    except FileExistsError as exc:
        raise CheckpointError("B3", f"{checkpoint} exists: it is never removed or replaced (no retry)") from exc
    except OSError as exc:
        raise CheckpointError("B3", f"{checkpoint} cannot be created: {exc}") from exc
    try:
        copied = copy_tree(project_dir, checkpoint, inventory)
        fsync_directory(job)
    except (CopyError, OSError) as exc:
        raise CheckpointError("B3", f"{exc}; the partial copy {checkpoint} is kept") from exc
    copy_s = clock() - copy_start
    changes = _source_changes(inventory, _source_walk(project_dir, tops, "B4"))
    if changes:
        raise CheckpointError("B4", f"{project_dir} changed during the copy: {_summary(changes)}")
    _read_back(checkpoint, inventory, copied)
    changes = _source_changes(inventory, _source_walk(project_dir, tops, "B6"))
    if changes:
        raise CheckpointError("B6", f"{project_dir} changed during the read-back: {_summary(changes)}")
    rehashed = _rehash_small(project_dir, aedt, copied)

    directories = sorted(rel for rel, e in inventory.items() if e.kind == "dir")
    listed = [{"path": rel, "size": copied[rel][0], "sha256": copied[rel][1]} for rel in sorted(copied)]
    total = sum(f["size"] for f in listed)
    seal = {"schema": SEAL_SCHEMA, "created_utc": _utc_now(),
            "receipt": {"path": RECEIPT_NAME, "sha256": receipt_sha}, "checkpoint": CHECKPOINT_DIR,
            "project": {"aedt": aedt, "results": results}, "directories": directories, "files": listed,
            "inventory_sha256": inventory_digest(directories, listed), "aedt_sha256": copied[aedt][1],
            "totals": {"files": len(listed), "bytes": total},
            "barrier": {"quiet_s": quiet_s, "wait_s": wait_s, "interval_s": interval_s, "waited_s": waited,
                        "walks": walks, "copy_s": copy_s, "rehashed_files": rehashed,
                        "page_cache_drop_requested": hasattr(os, "posix_fadvise")}}
    try:
        seal_sha = publish_bytes(job / SEAL_NAME, json_bytes(seal), on_published=on_sealed)
    except PublishError as exc:
        raise CheckpointError("B6", f"the seal was not published: {exc}") from exc
    now = clock()
    seconds = now - start
    log.info("checkpoint ready: %s sealed by %s (sha256 %s; %d files, %d bytes; waited %.1f s for quiet, copied in "
             "%.1f s, copied and sealed in %.1f s, %.1f s in all)", checkpoint, job / SEAL_NAME, seal_sha, len(listed),
             total, waited, copy_s, now - copy_start, seconds)
    return Checkpoint(job_root=job, checkpoint=checkpoint, seal_path=job / SEAL_NAME, seal_sha256=seal_sha,
                      receipt_sha256=receipt_sha, inventory_sha256=seal["inventory_sha256"],
                      aedt_sha256=seal["aedt_sha256"], files=len(listed), bytes=total, waited_s=waited,
                      seconds=seconds)


# --- verification against a seal (OR-058) --------------------------------------------------------------------------

def _path_problem(path: Any, tops: tuple[str, str]) -> str | None:
    if not isinstance(path, str) or not path:
        return f"the seal names a path {path!r} that is not a nonempty string"
    parts = path.split("/")
    if path.startswith("/") or "\\" in path or "\x00" in path or any(p in ("", ".", "..") for p in parts):
        return f"the seal names a path {path!r} that escapes the checkpoint or is not normalized"
    if parts[0] not in tops:
        return f"the seal names a path {path!r} outside {tops[0]} and {tops[1]}"
    return None


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def inventory_problems(seal: Any) -> list[str]:
    """What makes ``seal`` unusable as an inventory, whatever tree it is compared with: its schema and fixed names,
    the project's two items, every path (relative, normalized, beneath one of the two items: nothing escapes the
    checkpoint), sorted and unique entries, every parent listed, sizes and sha256s well formed, and its
    ``inventory_sha256``, ``aedt_sha256`` and ``totals`` true of its own lists."""
    if not isinstance(seal, dict):
        return ["the seal is not a JSON object"]
    problems = []
    if seal.get("schema") != SEAL_SCHEMA:
        problems.append(f"the seal's schema is {seal.get('schema')!r}, not {SEAL_SCHEMA}")
    if seal.get("checkpoint") != CHECKPOINT_DIR:
        problems.append(f"the seal names its checkpoint {seal.get('checkpoint')!r}, not {CHECKPOINT_DIR}")
    project = seal.get("project") if isinstance(seal.get("project"), dict) else {}
    aedt, results = project.get("aedt"), project.get("results")
    if not (isinstance(aedt, str) and aedt.endswith(".aedt") and len(aedt) > len(".aedt") and "/" not in aedt
            and _path_problem(aedt, (aedt, "")) is None) or results != aedt[:-len(".aedt")] + ".aedtresults":
        return problems + [f"the seal's project items are {aedt!r} and {results!r}, not <name>.aedt and "
                           "<name>.aedtresults"]
    tops = (aedt, results)
    directories, files = seal.get("directories"), seal.get("files")
    if not isinstance(directories, list) or not isinstance(files, list) \
            or not all(isinstance(f, dict) for f in files):
        return problems + ["the seal's directories and files are not lists of paths and records"]
    paths = [f.get("path") for f in files]
    for path in directories + paths:
        problem = _path_problem(path, tops)
        if problem:
            problems.append(problem)
    if problems:
        return problems
    for f in files:
        if set(f) != {"path", "size", "sha256"} or isinstance(f["size"], bool) or not isinstance(f["size"], int) \
                or f["size"] < 0 or not _is_sha256(f["sha256"]):
            problems.append(f"the seal's record of {f.get('path')!r} is malformed")
    if directories != sorted(set(directories)) or paths != sorted(set(paths)) or set(directories) & set(paths):
        problems.append("the seal's paths are not sorted, unique and each a directory or a file")
    if aedt not in paths or results not in directories:
        problems.append(f"the seal does not list {aedt} as a file and {results} as a directory")
    listed = set(directories)
    for path in directories + paths:
        parent = path.rpartition("/")[0]
        if parent and parent not in listed:
            problems.append(f"the seal lists {path!r} without its directory {parent!r}")
    if problems:
        return problems
    if seal.get("inventory_sha256") != inventory_digest(directories, files):
        problems.append("the seal's inventory_sha256 is not the digest of its own inventory")
    if seal.get("aedt_sha256") != next(f["sha256"] for f in files if f["path"] == aedt):
        problems.append(f"the seal's aedt_sha256 is not its record of {aedt}")
    if seal.get("totals") != {"files": len(files), "bytes": sum(f["size"] for f in files)}:
        problems.append("the seal's totals are not those of its own inventory")
    return problems


def verify_tree(root: str | os.PathLike, seal: Mapping[str, Any], *, hashes: bool = True) -> VerifiedTree:
    """Check ``root`` against ``seal``'s inventory, for a source's checkpoint and a staged copy alike (OR-058):
    the seal well formed (``inventory_problems``); ``root`` a directory reached without following a link at its last
    component; beneath it, walked with no link followed, exactly the sealed directories and files (a missing, extra
    or wrong-kind entry, a symlink or another kind of entry is refused), every file private (one link) and of its
    sealed size; with ``hashes``, every file read once and its sha256 the sealed one.

    ``hashes=False`` is the structural check that staging makes first: staging then reads each checkpoint file once
    while copying it (``copy_tree``, its digests compared with the seal), and checks the private copy with
    ``verify_tree(copy, seal)``. Reads nothing but ``root``'s tree; writes nothing. Raises ``RecoveryRefused``."""
    root = Path(root)
    problems = inventory_problems(seal)
    if problems:
        raise RecoveryRefused(f"the seal cannot be used: {_summary(problems)}")
    try:
        st = os.lstat(root)
    except OSError as exc:
        raise RecoveryRefused(f"{root} cannot be read: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise RecoveryRefused(f"{root} is a symlink: a checkpoint or staged copy is never reached through a link")
    if not stat.S_ISDIR(st.st_mode):
        raise RecoveryRefused(f"{root} is not a directory")
    try:
        found, problems = walk(root)
    except OSError as exc:
        raise RecoveryRefused(f"{root} cannot be walked without following a link: {exc}") from exc
    files = {f["path"]: f for f in seal["files"]}
    expected = {**{d: "dir" for d in seal["directories"]}, **{p: "file" for p in files}}
    problems += _structure_problems(found, expected)
    for path, record in files.items():
        entry = found.get(path)
        if entry is None or entry.kind != "file":
            continue
        if entry.size != record["size"]:
            problems.append(f"{path}: {entry.size} bytes, the seal says {record['size']}")
        if entry.nlink != 1:
            problems.append(f"{path} has {entry.nlink} links: not a private copy")
    if problems:
        raise RecoveryRefused(f"{root} does not match its seal: {_summary(problems)}")
    if hashes:
        fd = os.open(root, _DIR_FLAGS)
        try:
            for path, record in files.items():
                try:
                    n, digest = _hash_beneath(fd, path)
                except (OSError, ValueError) as exc:
                    problems.append(f"{path} cannot be read: {exc}")
                    continue
                if (n, digest) != (record["size"], record["sha256"]):
                    problems.append(f"{path}: {n} bytes, sha256 {digest}; the seal says {record['size']} bytes, "
                                    f"sha256 {record['sha256']}")
        finally:
            os.close(fd)
        if problems:
            raise RecoveryRefused(f"{root} does not match its seal: {_summary(problems)}")
    return VerifiedTree(root=root, files=len(files), bytes=sum(f["size"] for f in files.values()),
                        inventory_sha256=seal["inventory_sha256"])


def read_source_evidence(job_root: str | os.PathLike) -> SourceEvidence:
    """A source job's receipt and seal, each read once beneath the job directory without following a link, for
    either recovery route, as its first step (OR-058): the receipt of schema ``SCHEMA`` naming ``SEAL_NAME``; the
    seal well formed and binding the receipt's exact sha256; and, when the job holds ``stopped.json``, a stop not
    recorded in stage ``checkpoint`` and not one that interrupted it (a way-out stop whose ``interrupted_stage`` is
    ``checkpoint``): such a source is never a trusted recovery, whatever its seal says, since the stop may have landed
    anywhere in the barrier. An unreadable ``stopped.json`` refuses as well. Reads only the job
    directory's three files: never ``<job>/project/`` and not the checkpoint (``verify_tree`` or ``verify_source``).
    Writes nothing. Raises ``RecoveryRefused``."""
    job = Path(job_root)
    try:
        st = os.lstat(job)
    except OSError as exc:
        raise RecoveryRefused(f"the source job {job} cannot be read: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise RecoveryRefused(f"the source job {job} is a symlink: a source is named by its own directory")
    if not stat.S_ISDIR(st.st_mode):
        raise RecoveryRefused(f"the source job {job} is not a directory")
    try:
        jfd = os.open(job, _DIR_FLAGS)
    except OSError as exc:
        raise RecoveryRefused(f"the source job {job} cannot be opened: {exc}") from exc
    try:
        receipt_bytes = _evidence(jfd, job, RECEIPT_NAME)
        if receipt_bytes is None:
            raise RecoveryRefused(f"no {RECEIPT_NAME} in {job}: no completed solve is recorded there")
        receipt = _parsed(receipt_bytes, job / RECEIPT_NAME)
        problems = _receipt_problems(receipt)
        if problems:
            raise RecoveryRefused(f"{job / RECEIPT_NAME}: {'; '.join(problems)}")
        receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
        seal_bytes = _evidence(jfd, job, SEAL_NAME)
        if seal_bytes is None:
            raise RecoveryRefused(f"{job} has {RECEIPT_NAME} but no seal ({SEAL_NAME}): the save returned True but "
                                  "the checkpoint was never sealed, so there is no trusted recovery")
        seal = _parsed(seal_bytes, job / SEAL_NAME)
        problems = inventory_problems(seal)
        binding = seal.get("receipt") if isinstance(seal, dict) else None
        if not isinstance(binding, dict) or binding.get("path") != RECEIPT_NAME \
                or binding.get("sha256") != receipt_sha:
            problems.append(f"the seal does not bind this {RECEIPT_NAME} (sha256 {receipt_sha})")
        if problems:
            raise RecoveryRefused(f"{job / SEAL_NAME}: {_summary(problems)}")
        stopped_bytes = _evidence(jfd, job, STOPPED_NAME)
        stopped = None
        if stopped_bytes is not None:
            try:
                stopped = json.loads(stopped_bytes)
            except ValueError as exc:
                raise RecoveryRefused(f"{job / STOPPED_NAME} cannot be read ({exc}), so a stop in stage "
                                      f"{CHECKPOINT_STAGE} cannot be ruled out") from exc
            if not isinstance(stopped, dict):
                raise RecoveryRefused(f"{job / STOPPED_NAME} is not a JSON object, so a stop in stage "
                                      f"{CHECKPOINT_STAGE} cannot be ruled out")
            if stopped.get("stage") == CHECKPOINT_STAGE:
                raise RecoveryRefused(f"{job} was stopped in stage {CHECKPOINT_STAGE} ({STOPPED_NAME}): its "
                                      "checkpoint is not a trusted recovery source, whatever its seal says; the "
                                      "evidence is kept")
            if stopped.get("interrupted_stage") == CHECKPOINT_STAGE:
                raise RecoveryRefused(f"{job} was stopped in stage {stopped.get('stage')} while the "
                                      f"{CHECKPOINT_STAGE} was under way ({STOPPED_NAME}, interrupted_stage "
                                      f"{CHECKPOINT_STAGE}): it is not a trusted recovery source, whatever its seal "
                                      "says (failing closed); the evidence is kept")
    finally:
        os.close(jfd)
    return SourceEvidence(job_root=job, receipt_bytes=receipt_bytes, receipt_sha256=receipt_sha, receipt=receipt,
                          seal_bytes=seal_bytes, seal_sha256=hashlib.sha256(seal_bytes).hexdigest(), seal=seal,
                          stopped=stopped)


def _evidence(jfd: int, job: Path, name: str) -> bytes | None:
    try:
        return _read_regular_at(jfd, name, job)
    except (OSError, ValueError) as exc:
        raise RecoveryRefused(str(exc) if isinstance(exc, ValueError) else f"{job / name} cannot be read: {exc}") \
            from exc


def _parsed(data: bytes, path: Path) -> Any:
    try:
        return json.loads(data)
    except ValueError as exc:
        raise RecoveryRefused(f"{path} is not JSON: {exc}") from exc


def verify_source(job_root: str | os.PathLike) -> SourceEvidence:
    """``read_source_evidence`` and then ``verify_tree`` of ``<job>/checkpoint`` against its seal, every file read:
    the full check of a source before it is used. Never touches ``<job>/project/``; writes nothing."""
    evidence = read_source_evidence(job_root)
    return replace(evidence, tree=verify_tree(Path(job_root) / CHECKPOINT_DIR, evidence.seal))


# --- the source lease (HF-058(2), OR-058) -----------------------------------------------------------------------------

_MISSING = object()


def launch_scope_identity(lease: Mapping[str, Any]) -> dict:
    """The incarnation of a lease's launch scope as a solve record names it, {began_utc, launcher, boot_id}, from the
    record's ``scope`` (written by the guard's ``begin_launch_scope``); each None when absent. The runner writes it
    into ``solved.json`` from its held lease, and ``source_lease_problems`` compares it with the released record."""
    scope = lease.get("scope") if isinstance(lease, Mapping) else None
    scope = scope if isinstance(scope, Mapping) else {}
    return json.loads(json.dumps({k: scope.get(k) for k in ("began_utc", "launcher", "boot_id")}))


def _field(record: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(record, Mapping) or key not in record:
            return _MISSING
        record = record[key]
    return record


SLURM_FIELDS = (("SLURM_JOB_ID", "slurm_job_id", "Slurm job"),
                ("SLURM_ARRAY_JOB_ID", "slurm_array_job_id", "array job"),
                ("SLURM_ARRAY_TASK_ID", "slurm_array_task_id", "array task"),
                ("SLURMD_NODENAME", "slurm_node", "Slurm node"))


def source_lease_problems(receipt: Mapping[str, Any], guard_root: str | os.PathLike, *,
                          start: Mapping[str, Any] | None = None) -> list[str]:
    """Why the source's launch lease does not clear its solve for recovery; empty when it does (HF-058(2), OR-058).

    The lease is read by the receipt's ``lease`` id from the configured shared guard at ``guard_root``, without the
    lock (``licence_guard.read_lease``). It must be released, and its recorded launch scope must match the receipt:
    the solving ``host`` and Slurm node; the Slurm job, array job and array task (``slurm``); the scope's incarnation
    (``launch_scope``: {began_utc, launcher, boot_id}, as ``launch_scope_identity`` gives it); and the solving project
    and design, the lease's identity (and its scope's) against ``project.job_copy`` and ``project.base_design``,
    compared as recorded strings, so a source directory renamed since its solve still matches and nothing on disk is
    touched. For a plan run (a receipt whose ``plan`` is set), ``start`` (the original ``start.json``) must be given
    and agree with the receipt on the host, the Slurm job, the job id and root, and the plan; a config run's receipt
    (``plan`` null) needs none. Missing, unreadable, inconsistent or still-held evidence is a problem. The check never
    releases or changes a lease, and writes nothing (HF-058(2))."""
    from bbsim import licence_guard     # lazy: the assembler's --verify path stays standard library only

    lease_id = _field(receipt, "lease")
    if not isinstance(lease_id, str) or not lease_id:
        return [f"the solve record names no launch lease (lease {None if lease_id is _MISSING else lease_id!r}), so "
                "its source cannot be shown to be cleaned up"]
    try:
        lease = licence_guard.read_lease(guard_root, lease_id)
    except licence_guard.GuardError as exc:
        return [f"the source's launch lease {lease_id} cannot be read in the guard {guard_root}: {exc}"]
    problems = []
    state = lease.get("state")
    if state != licence_guard.LEASE_RELEASED:
        problems.append(f"the source's launch lease {lease_id} is {state} (cleanup {lease.get('cleanup')}), not "
                        "released: recovery is blocked until it is released after its cleanup is verified "
                        "(scope-check, then release; HF-058(2)); this is no reason to solve again")
    scope = lease.get("scope")
    if not isinstance(scope, Mapping):
        return problems + [f"the source's launch lease {lease_id} recorded no launch scope"]

    def same(what: str, recorded: Any, observed: Any) -> None:
        if recorded is _MISSING:
            problems.append(f"the solve record has no {what}")
        elif observed is _MISSING:
            problems.append(f"the launch lease {lease_id} has no {what}")
        elif recorded != observed:
            problems.append(f"the solve record's {what} is {recorded!r}, the launch lease {lease_id}'s {observed!r}")

    same("host", _field(receipt, "host"), _field(scope, "host"))
    for env_name, scope_name, what in SLURM_FIELDS:
        same(f"{what} ({env_name})", _field(receipt, "slurm", env_name), _field(scope, scope_name))
    for key in ("began_utc", "launcher", "boot_id"):
        same(f"launch scope {key}", _field(receipt, "launch_scope", key), _field(scope, key))
    if not _field(receipt, "launch_scope", "began_utc") or not _field(receipt, "launch_scope", "launcher"):
        problems.append("the solve record's launch scope has no start time or launcher")
    for where, identity in (("identity", lease.get("identity")), ("scope identity", scope.get("identity"))):
        same(f"project ({where})", _field(receipt, "project", "job_copy"), _field(identity, "project"))
        same(f"design ({where})", _field(receipt, "project", "base_design"), _field(identity, "design"))
    if not isinstance(_field(receipt, "project", "job_copy"), str):
        problems.append("the solve record's project path is not a string")
    plan = _field(receipt, "plan")
    if plan is _MISSING:
        problems.append("the solve record has no plan field, so whether its start.json must be checked cannot be "
                        "told")
    elif plan is not None and start is None:
        problems.append("the solve record is a plan run's, whose lease is checked against its start.json, and no "
                        "start.json was given")
    if start is not None:
        def agree(what: str, recorded: Any, started: Any) -> None:
            if recorded is _MISSING or started is _MISSING or recorded != started:
                problems.append(f"start.json's {what} is {None if started is _MISSING else started!r}, the solve "
                                f"record's {None if recorded is _MISSING else recorded!r}")

        agree("host", _field(receipt, "host"), _field(start, "host"))
        for env_name, _, what in SLURM_FIELDS:
            agree(f"{what} ({env_name})", _field(receipt, "slurm", env_name), _field(start, "slurm", env_name))
        agree("job id", _field(receipt, "job", "id"), _field(start, "job_id"))
        agree("job root", _field(receipt, "job", "root"), _field(start, "job_root"))
        agree("plan", _field(receipt, "plan"), _field(start, "plan"))
    return problems


# --- a re-extraction's record and source, against the plan task (OR-058, HF-059, HF-058(2)) ------------------------

def _same_path(recorded: Any, expected: Any) -> bool:
    """Whether ``recorded`` names the path ``expected``: equal as spelled, or else once each is resolved, for this
    comparison only (``/home`` is ``/resnick/home`` on the cluster); what is recorded stays as spelled."""
    if not isinstance(recorded, str) or not recorded or not isinstance(expected, (str, os.PathLike)):
        return False
    expected = os.fspath(expected)
    if recorded == expected:
        return True
    try:
        return os.path.realpath(recorded) == os.path.realpath(expected)
    except (OSError, ValueError):
        return False


def _same_json(a: Any, b: Any) -> bool:
    try:
        return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    except (TypeError, ValueError):
        return False


def _config_differences(ours: Any, recorded: Any, prefix: str = "") -> list[str]:
    """The dotted fields where the task's config ``ours`` (as ``config_to_dict`` gives it) and the record's
    ``recorded`` differ, compared as JSON, each with both values: the runner's own listing, kept here so the checks
    before a re-extraction import no runner (OR-058)."""
    if isinstance(ours, Mapping) and isinstance(recorded, Mapping):
        found: list[str] = []
        for key in sorted(set(ours) | set(recorded), key=str):
            name = f"{prefix}.{key}" if prefix else str(key)
            if key not in recorded:
                found.append(f"{name}: not recorded, this run's {ours[key]!r}")
            elif key not in ours:
                found.append(f"{name}: recorded {recorded[key]!r}, not in this run's")
            else:
                found += _config_differences(ours[key], recorded[key], name)
        return found
    if _same_json(ours, recorded):
        return []
    return [f"{prefix or 'config'}: recorded {recorded!r}, this run's {ours!r}"]


def _derived_problems(cfg: Any, record: Mapping[str, Any]) -> list[str]:
    """Where the record's run design, setup, far-field sphere and grids and incidence grids are not those ``cfg``
    derives: the runner's check of a source's records, as a list, kept here so the checks before a re-extraction import
    no runner (OR-058)."""
    import numpy as np

    from bbsim.hfss_setup import far_field_sphere
    from bbsim.naming import frequency_design_name, setup_name
    from bbsim.sampling import incident_angle_values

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
        except (TypeError, ValueError, OverflowError):
            return False

    problems = []
    for (section, key), value in derived.items():
        recorded = _field(record, section, key)
        if recorded is _MISSING:
            problems.append(f"the solve record has no {section}.{key}")
        elif not same(recorded, value):
            problems.append(f"{section}.{key}: recorded {recorded!r}, derived {value!r}")
    return problems


def _lattice_problems(record: Mapping[str, Any], plan: Mapping[str, Any], index: int) -> list[str]:
    """The record's exit lattice against the plan task's (``array_plan.lattice_problems``, the comparison the runner
    and the array_run check make): its declared grid along y_e and z_e (metres), its steps along all three axes, and
    its lattice point count."""
    from bbsim import array_plan

    tasks = plan.get("tasks")
    task = tasks[index] if isinstance(tasks, list) and 0 <= index < len(tasks) else None
    lattice = task.get("lattice") if isinstance(task, Mapping) else None
    try:
        plan_lo, plan_hi, plan_step = ([float(v) for v in lattice[name]] for name in ("lo_mm", "hi_mm", "step_mm"))
        plan_counts = list(lattice["counts"])
        if not (len(plan_lo) == len(plan_hi) == len(plan_step) == len(plan_counts) == 3
                and all(type(c) is int for c in plan_counts)):
            raise ValueError("not three bounds, steps and counts")
    except (KeyError, TypeError, ValueError) as exc:
        return [f"the plan task {index}'s lattice {lattice!r} is not a lattice record ({exc})"]
    exit_field = record.get("exit_field")
    if not isinstance(exit_field, Mapping):
        return [f"the solve record's exit_field is {exit_field!r}, not the plan task's lattice"]
    grid, step = exit_field.get("grid"), exit_field.get("step_mm")
    try:
        lo, hi, counts = [plan_lo[0]], [plan_hi[0]], [plan_counts[0]]
        for name in ("y_e", "z_e"):
            axis = grid[name]
            lo.append(float(axis["min"]) * 1e3)
            hi.append(float(axis["max"]) * 1e3)
            if type(axis["count"]) is not int:
                raise ValueError(f"its {name} count {axis['count']!r} is not an integer")
            counts.append(axis["count"])
        steps = [float(v) for v in step]
        if len(steps) != 3 or not all(math.isfinite(v) for v in lo + hi + steps):
            raise ValueError("its bounds and steps are not three finite numbers each")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return [f"the solve record's exit_field grid {grid!r} and step_mm {step!r} are not a lattice ({exc})"]
    problems = array_plan.lattice_problems("the solve record's exit lattice", lo, hi, steps, counts, plan_lo, plan_hi,
                                           plan_step, plan_counts, axes=(0, 1, 2))
    points = math.prod(plan_counts)
    if type(exit_field.get("lattice_points")) is not int or exit_field.get("lattice_points") != points:
        problems.append(f"the solve record's exit_field.lattice_points {exit_field.get('lattice_points')!r} is not "
                        f"the plan task's {points}")
    return problems


def record_problems(data: bytes, sha256: str, *, plan: Mapping[str, Any], plan_path: str | os.PathLike,
                    plan_sha256: str, index: int, cfg: Any, reference: Mapping[str, Any] | None) -> list[str]:
    """Why the solve record ``data`` (its bytes as read) is not the plan task's; empty when it is (OR-058). Never
    raises and reads nothing; the routes refuse on any problem.

    ``plan`` is the plan read from ``plan_path`` with ``plan_sha256``, ``index`` the task, ``cfg`` the task's config
    (``array_plan.task_config``) and ``reference`` the plan's frozen HF-041 reference object as read (None for a probe
    plan). The checks: the bytes have ``sha256`` and are a JSON object of schema ``SCHEMA``; ``plan`` is this plan's
    path (as spelled, or the same file), sha256 and index; ``config`` equals ``config_to_dict(cfg)`` as JSON, the
    differing fields named; ``project``: ``source_path`` the plan's project copy, ``source_sha256`` and
    ``job_copy_sha256_before_run`` the plan's project digest, ``dataset_id_record`` the plan's frozen record giving the
    plan's dataset; ``git_commit`` and ``environment_state`` the plan's commit, clean, with the plan's PyAEDT, as is
    ``versions.pyaedt``; ``column_order_reference`` null for a probe plan, else naming the sha256 of the reference's
    canonical JSON (keys sorted, compact; HF-041); the exit lattice the task's (``array_plan.lattice_problems``); the
    run design, setup, far-field sphere and incidence grids those ``cfg`` derives; the gap vacuum; and
    ``solver.solved_variations`` exactly Ephi 0 and 1, one variation each (HF-058)."""
    try:
        return _record_problems(data, sha256, plan, plan_path, plan_sha256, index, cfg, reference)
    except Exception as exc:                 # a malformed record or plan is a problem, never a crash of the route
        return [f"the solve record cannot be checked against the plan task: {type(exc).__name__}: {exc}"]


def _record_problems(data: bytes, sha256: str, plan: Mapping[str, Any], plan_path: str | os.PathLike,
                     plan_sha256: str, index: int, cfg: Any, reference: Mapping[str, Any] | None) -> list[str]:
    from bbsim.config import config_to_dict
    from bbsim.geometry_spec import is_vacuum, vacuum_refusal

    actual = hashlib.sha256(bytes(data)).hexdigest()
    if actual != sha256:
        return [f"the solve record's bytes have sha256 {actual}, not the {sha256!r} given"]
    try:
        record = json.loads(bytes(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return [f"the solve record is not UTF-8 JSON ({exc})"]
    if not isinstance(record, dict):
        return [f"the solve record is not a JSON object but {type(record).__name__}"]
    if record.get("schema") != SCHEMA:
        return [f"the solve record's schema is {record.get('schema')!r}, not {SCHEMA}"]
    problems: list[str] = []

    task = record.get("plan")
    if not isinstance(task, Mapping):
        problems.append(f"the solve record's plan is {task!r}, not this plan's task {index} (a config run's record "
                        "is not a plan task's)")
    else:
        if not _same_path(task.get("path"), plan_path):
            problems.append(f"the solve record's plan.path {task.get('path')!r} is not this plan {plan_path}")
        if task.get("sha256") != plan_sha256:
            problems.append(f"the solve record's plan.sha256 {task.get('sha256')!r} is not this plan's {plan_sha256}")
        if not _same_json(task.get("index"), index):
            problems.append(f"the solve record's plan.index {task.get('index')!r} is not task {index}")

    ours = config_to_dict(cfg)
    recorded = record.get("config", _MISSING)
    if recorded is _MISSING:
        problems.append("the solve record has no config")
    elif not _same_json(ours, recorded):
        problems.append("the solve record's config is not the plan task's: "
                        + _summary(_config_differences(ours, recorded)))

    planned = plan.get("project") if isinstance(plan.get("project"), Mapping) else {}
    planned_record = planned.get("record") if isinstance(planned.get("record"), Mapping) else {}
    project = record.get("project")
    if not isinstance(project, Mapping):
        problems.append(f"the solve record's project is {project!r}, not an object")
    else:
        if not _same_path(project.get("source_path"), planned.get("copy")):
            problems.append(f"the solve record's project.source_path {project.get('source_path')!r} is not the plan's "
                            f"project copy {planned.get('copy')!r}")
        for name in ("source_sha256", "job_copy_sha256_before_run"):
            if not _is_sha256(project.get(name)) or project.get(name) != planned.get("sha256"):
                problems.append(f"the solve record's project.{name} {project.get(name)!r} is not the plan's project "
                                f"sha256 {planned.get('sha256')!r}")
        frozen = project.get("dataset_id_record")
        if not isinstance(frozen, Mapping):
            problems.append(f"the solve record's project.dataset_id_record is {frozen!r}, not the plan's frozen "
                            "record")
        else:
            if not _same_path(frozen.get("path"), planned_record.get("copy")):
                problems.append(f"the solve record's project.dataset_id_record.path {frozen.get('path')!r} is not the "
                                f"plan's frozen record {planned_record.get('copy')!r}")
            if frozen.get("dataset_id") is None or frozen.get("dataset_id") != plan.get("dataset_id"):
                problems.append(f"the solve record's project.dataset_id_record.dataset_id "
                                f"{frozen.get('dataset_id')!r} is not the plan's dataset {plan.get('dataset_id')!r}")

    code = plan.get("code") if isinstance(plan.get("code"), Mapping) else {}
    commit, pyaedt = code.get("commit"), code.get("pyaedt_version")
    if not isinstance(record.get("git_commit"), str) or record.get("git_commit") != commit:
        problems.append(f"the solve record's git_commit {record.get('git_commit')!r} is not the plan's commit "
                        f"{commit!r}")
    state = record.get("environment_state")
    if not isinstance(state, Mapping):
        problems.append(f"the solve record's environment_state is {state!r}, not an object")
    else:
        if state.get("commit") != commit:
            problems.append(f"the solve record's environment_state.commit {state.get('commit')!r} is not the plan's "
                            f"commit {commit!r}")
        if state.get("dirty") is not False:
            problems.append(f"the solve record's environment_state.dirty is {state.get('dirty')!r}: the solve did not "
                            "run from a clean checkout")
        if state.get("pyaedt_version") != pyaedt:
            problems.append(f"the solve record's environment_state.pyaedt_version {state.get('pyaedt_version')!r} is "
                            f"not the plan's {pyaedt!r}")
    installed = _field(record, "versions", "pyaedt")
    if installed is _MISSING:
        problems.append("the solve record has no versions.pyaedt")
    elif installed != pyaedt:
        problems.append(f"the solve record's versions.pyaedt {installed!r} is not the plan's {pyaedt!r}")

    block = record.get("column_order_reference", _MISSING)
    if reference is None:
        if block is not None:
            problems.append(f"the solve record's column_order_reference is {block!r}, but the plan records none (a "
                            "probe task writes no schema 2)")
    else:
        canonical = json.dumps(reference, sort_keys=True, separators=(",", ":")).encode("utf-8")
        expected = hashlib.sha256(canonical).hexdigest()
        if not isinstance(block, Mapping) or block.get("object_sha256") != expected:
            problems.append(f"the solve record's column_order_reference {None if block is _MISSING else block!r} does "
                            f"not name the plan's frozen HF-041 reference (object sha256 {expected})")

    problems += _lattice_problems(record, plan, index)
    problems += _derived_problems(cfg, record)

    material = _field(record, "geometry", "material")
    if material is _MISSING or not is_vacuum(material):
        problems.append(f"the solve record's gap {vacuum_refusal(None if material is _MISSING else material)}")

    solved = _field(record, "solver", "solved_variations")
    found = ([re.findall(r"Ephi='([^']*)'", v) for v in solved]
             if isinstance(solved, list) and all(isinstance(v, str) for v in solved) else None)
    if found is None or any(len(f) != 1 for f in found) or sorted(f[0] for f in found) != ["0", "1"]:
        problems.append(f"the solve record's solver.solved_variations "
                        f"{None if solved is _MISSING else solved!r} does not hold exactly Ephi 0 and 1, one "
                        "variation each (HF-058)")
    return problems


def source_problems(source_job: str | os.PathLike, *, plan: Mapping[str, Any], plan_path: str | os.PathLike,
                    plan_sha256: str, index: int, guard_root: str | os.PathLike, receipt_sha256: str | None = None,
                    checkpoint_sha256: str | None = None, evidence: SourceEvidence | None = None) -> list[str]:
    """Why ``source_job`` is not a trusted re-extraction source of the plan task ``index``; empty when it is (OR-058,
    HF-058(2)). Run before a re-extraction starts; never raises, writes nothing, and never reads, stats or lists the
    source's ``project/``.

    - The job lies directly in its task's folder ``<jobs_root>/<dataset_id>_<label>/`` of the plan (as spelled, or the
      same directory): a job renamed inside that folder passes; one moved out of it, or with its whole run, is
      refused.
    - Its receipt and seal read once (``read_source_evidence``, or ``evidence`` already read by the caller): bound to
      each other, no stop recorded in stage ``checkpoint`` and none that interrupted it. ``receipt_sha256`` and
      ``checkpoint_sha256``, when given, are the digests pinned at submission; the seal's are compared again here.
    - Its checkpoint matches the seal by names, kinds and sizes (``verify_tree`` without hashes: the full hashes are
      compared when staging), and the seal's project is the receipt's ``project.job_copy`` by name.
    - Its ``start.json``, a regular file read beneath the job directory without following a link, names this plan
      (path, sha256) and task, with ``reextract`` absent or null (a re-extraction is never a source) and its
      ``job_root`` in the same task folder.
    - Its launch lease is released and matches the solve and the start record (``source_lease_problems``): a held
      lease or an unreadable guard blocks recovery."""
    try:
        return _source_problems(source_job, plan, plan_path, plan_sha256, index, guard_root, receipt_sha256,
                                checkpoint_sha256, evidence)
    except Exception as exc:                 # malformed evidence is a problem, never a crash of the route
        return [f"the source job {source_job} cannot be checked: {type(exc).__name__}: {exc}"]


def _source_problems(source_job: str | os.PathLike, plan: Mapping[str, Any], plan_path: str | os.PathLike,
                     plan_sha256: str, index: int, guard_root: str | os.PathLike, receipt_sha256: str | None,
                     checkpoint_sha256: str | None, evidence: SourceEvidence | None) -> list[str]:
    from bbsim.paths import job_root

    job = Path(source_job)
    tasks = plan.get("tasks")
    task = tasks[index] if isinstance(tasks, list) and 0 <= index < len(tasks) else None
    if not isinstance(task, Mapping) or not isinstance(plan.get("jobs_root"), str):
        return [f"the plan has no task {index} or no jobs root to place its source in"]
    stem = job_root(Path(plan["jobs_root"]), plan["dataset_id"], task["frequency_ghz"], "x").parent
    problems: list[str] = []
    if not _same_path(os.path.dirname(os.path.abspath(job)), stem):
        problems.append(f"the source job {job} is not in its task's folder {stem} under the plan's jobs root: a source "
                        "moved out of its stem, or with its whole run, is refused")
    if evidence is None:
        try:
            evidence = read_source_evidence(job)
        except RecoveryRefused as exc:
            return problems + [str(exc)]
    receipt, seal = evidence.receipt, evidence.seal
    if receipt_sha256 is not None and evidence.receipt_sha256 != receipt_sha256:
        problems.append(f"the source's {RECEIPT_NAME} has sha256 {evidence.receipt_sha256}, not the {receipt_sha256} "
                        "pinned at submission")
    if checkpoint_sha256 is not None and evidence.seal_sha256 != checkpoint_sha256:
        problems.append(f"the source's seal {SEAL_NAME} has sha256 {evidence.seal_sha256}, not the "
                        f"{checkpoint_sha256} pinned at submission")
    try:
        verify_tree(job / CHECKPOINT_DIR, seal, hashes=False)
    except RecoveryRefused as exc:
        problems.append(f"the source's checkpoint does not match its seal: {exc}")
    job_copy = _field(receipt, "project", "job_copy")
    if not isinstance(job_copy, str) or Path(job_copy).name != seal["project"]["aedt"]:
        problems.append(f"the seal's project {seal['project']['aedt']!r} is not the solve record's project.job_copy "
                        f"{None if job_copy is _MISSING else job_copy!r} by name")

    start = None
    try:
        jfd = os.open(job, _DIR_FLAGS)
    except OSError as exc:
        problems.append(f"the source job {job} cannot be opened to read its {START_NAME}: {exc}")
    else:
        try:
            data = _read_regular_at(jfd, START_NAME, job)
        except (OSError, ValueError) as exc:
            problems.append(f"the source's {START_NAME} cannot be read: {exc}")
        else:
            if data is None:
                problems.append(f"the source job {job} has no {START_NAME}: it is not a plan task's job")
            else:
                try:
                    start = json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    problems.append(f"the source's {START_NAME} is not JSON ({exc})")
                if start is not None and not isinstance(start, dict):
                    problems.append(f"the source's {START_NAME} is not a JSON object")
                    start = None
        finally:
            os.close(jfd)
    if start is not None:
        started = start.get("plan")
        if not isinstance(started, Mapping) or not _same_path(started.get("path"), plan_path) \
                or started.get("sha256") != plan_sha256 or not _same_json(started.get("index"), index):
            problems.append(f"the source's {START_NAME} names the plan {started!r}, not this plan's task {index} "
                            f"({plan_path}, {plan_sha256})")
        if start.get("reextract") is not None:
            problems.append(f"the source's {START_NAME} records the re-extraction {start.get('reextract')!r}: a "
                            "re-extraction is never a source; re-extract from the job that solved")
        root = start.get("job_root")
        if not isinstance(root, str) or not _same_path(os.path.dirname(root), stem):
            problems.append(f"the source's {START_NAME} names the job root {root!r}, not one in its task's folder "
                            f"{stem}")
    problems += source_lease_problems(receipt, guard_root, start=start)
    return problems


# --- the delete on pass (OR-058, OR-055) ---------------------------------------------------------------------------

def checkpoint_present(job_root: str | os.PathLike) -> bool:
    """Whether ``<job>/checkpoint`` or ``<job>/solve_checkpoint.json`` exists in any form (a link counts); True when it
    cannot be told (any error but a missing name), so the caller's delete runs and reports it."""
    job = Path(job_root)
    for name in (SEAL_NAME, CHECKPOINT_DIR):
        try:
            os.lstat(job / name)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _leftovers(job: Path) -> tuple[str, ...]:
    left = []
    for path in (job / SEAL_NAME, job / CHECKPOINT_DIR):
        try:
            if os.path.lexists(path):
                left.append(str(path))
        except OSError:
            left.append(str(path))
    return tuple(left)


def _signal_of(current: Any) -> str:
    return getattr(current, "signal", None) or "a stop"


def _remove_seal(job_fd: int) -> None:
    """Remove the seal beneath the open job directory (a name, never a link's target)."""
    os.unlink(SEAL_NAME, dir_fd=job_fd)


def _remove_copy(job_fd: int, stop_recorded: Callable[[], Any]) -> bool:
    """Remove ``checkpoint/`` beneath the open job directory entry by entry, no link followed (a link is removed as a
    name), checking for a stop before each entry; False when a stop ended it early, leaving the rest."""
    fd = os.open(CHECKPOINT_DIR, _DIR_FLAGS, dir_fd=job_fd)
    try:
        if not _remove_entries(fd, stop_recorded):
            return False
    finally:
        os.close(fd)
    os.rmdir(CHECKPOINT_DIR, dir_fd=job_fd)
    return True


def _remove_entries(dfd: int, stop_recorded: Callable[[], Any]) -> bool:
    for name in sorted(os.listdir(dfd)):
        if stop_recorded() is not None:
            return False
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            sub = os.open(name, _DIR_FLAGS, dir_fd=dfd)
            try:
                if not _remove_entries(sub, stop_recorded):
                    return False
            finally:
                os.close(sub)
            os.rmdir(name, dir_fd=dfd)
        else:
            os.unlink(name, dir_fd=dfd)
    return True


def delete_checkpoint(job_root: str | os.PathLike, *,
                      stop_recorded: Callable[[], Any] | None = None) -> DeleteOutcome:
    """Remove a passed run's ``<job>/solve_checkpoint.json``, then its ``<job>/checkpoint/`` (OR-058). Never raises:
    a refusal, a failure or a stop is logged with what it left in place, and the run's verdict stands. The receipt
    ``solved.json`` and the working project and results stay (OR-055).

    Only those two names in the job are touched, beneath the job directory opened without following a link: a job
    directory that is itself a link, a seal that is not a regular file, or a checkpoint that is not a directory (a
    link included) removes nothing. Inside the copy a link is removed as a name, never followed. A job with neither
    is a no-op. ``stop_recorded`` (default ``bbsim.stop.current``) is asked before anything is removed (a stop: both
    are kept), after the seal is removed (a stop: the copy is left) and before each entry of the copy (a stop: the
    rest is left); one line names the stop and the leftover. The caller runs this inside a way out, where a signal
    is recorded and never raised (HF-059)."""
    job = Path(job_root)
    stop_recorded = stop.current if stop_recorded is None else stop_recorded
    try:
        return _delete(job, stop_recorded)
    except Exception as exc:  # noqa: BLE001 - a failed delete changes no verdict: logged with its leftover
        reason = f"{type(exc).__name__}: {exc}"
        left = _leftovers(job)
        log.error("checkpoint delete failed (%s); left in place: %s; the run's verdict stands (OR-058)", reason,
                  ", ".join(left) or "nothing")
        return DeleteOutcome(False, left, reason)


def _delete(job: Path, stop_recorded: Callable[[], Any]) -> DeleteOutcome:
    seal, copy = job / SEAL_NAME, job / CHECKPOINT_DIR
    current = stop_recorded()
    if current is not None:
        left = _leftovers(job)
        if left:
            log.warning("stop: %s recorded before the checkpoint's delete; %s kept", _signal_of(current),
                        " and ".join(left))
        return DeleteOutcome(False, left, "a stop was recorded before the delete" if left else None)
    try:
        st = os.lstat(job)
    except FileNotFoundError:
        return DeleteOutcome(False)
    if stat.S_ISLNK(st.st_mode):
        left = _leftovers(job)
        log.error("checkpoint delete: the job directory %s is a symlink; the delete follows no link, so nothing is "
                  "removed; left in place: %s", job, ", ".join(left) or "nothing")
        return DeleteOutcome(False, left, "the job directory is a symlink")
    jfd = os.open(job, _DIR_FLAGS)
    try:
        def lstat_at(name: str) -> os.stat_result | None:
            try:
                return os.stat(name, dir_fd=jfd, follow_symlinks=False)
            except FileNotFoundError:
                return None

        seal_st, copy_st = lstat_at(SEAL_NAME), lstat_at(CHECKPOINT_DIR)
        if seal_st is None and copy_st is None:
            log.debug("no checkpoint in %s: nothing to delete", job)
            return DeleteOutcome(False)
        odd = []
        if seal_st is not None and not stat.S_ISREG(seal_st.st_mode):
            odd.append(f"{seal} is not a regular file")
        if copy_st is not None and not stat.S_ISDIR(copy_st.st_mode):
            odd.append(f"{copy} is not a directory")
        if odd:
            left = _leftovers(job)
            log.error("checkpoint delete: %s; the delete follows no link, so nothing is removed; left in place: %s",
                      "; ".join(odd), ", ".join(left))
            return DeleteOutcome(False, left, "; ".join(odd))
        if seal_st is not None:
            _remove_seal(jfd)
        current = stop_recorded()
        if current is None and copy_st is not None and not _remove_copy(jfd, stop_recorded):
            current = stop_recorded() or current
        if current is not None:
            left = (str(copy),) if os.path.lexists(copy) else ()
            log.warning("stop: %s recorded during the checkpoint's delete: the seal %s is removed; left in place: %s "
                        "(a passed task is never a recovery source)", _signal_of(current), seal,
                        ", ".join(left) or "nothing")
            return DeleteOutcome(False, left, "a stop cut the delete short")
    finally:
        os.close(jfd)
    log.info("checkpoint deleted after the pass: %s and %s removed; %s and the working project stay (OR-058, OR-055)",
             copy, seal, job / RECEIPT_NAME)
    return DeleteOutcome(True)
