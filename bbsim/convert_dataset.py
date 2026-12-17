"""Convert one schema-2.0 dataset on disk into a 3.0 dataset, with no AEDT and no licence (OR-062).

``python -m bbsim.convert_dataset --source DIR --out DIR [--stem STEM] [--manifest FILE]``

The source holds one dataset: ``<stem>.dataset.json`` beside ``<stem>_Ephi=0`` and ``<stem>_Ephi=1``. In a folder
with several sidecars (a tree's ``waveguides/``) ``--stem`` picks one. The new dataset keeps the basenames.

- Everything is read and checked before anything is written: the 2.0 sidecar (major 2, its ``transmittance``
  strings, its column declarations, one record per declared key in every keyed list), both tables of each
  polarization against the four ``files`` entries (sha256, bytes, rows), every number finite, every row at one
  declared key, the Ephi column, |Re S| and W, the interim dark and lit records, IngoingPower (A I) and
  InterceptFactor.
- OutgoingPower becomes the sidecar's |Re S| over the exit face (``outgoing_power_abs_re_s_w``), exactly 0 where that
  is dark by ``dataset_v2.is_dark``; ``t`` is OutgoingPower / (A I); the six field values are divided by their key's W;
  InterceptFactor is dropped. ``far_field.csv`` and any per-polarization ``manifest.json`` are copied byte for byte.
- The raw signed flux comes from ``exit_field.raw_powers_per_key`` of a run manifest whose sha256 is the sidecar's
  ``provenance.manifest_sha256``; without one, a 2.0-lit record gets ``t_flux * A I`` and a 2.0-dark record null.
- Of the 3.0 writer's stops, three refuse the conversion (``REFUSED:``, nothing written): a record dark by |Re S|
  whose known flux is above the floor; a record lit by |Re S| whose weighted tangential field norm (sum w |E_t|^2 of
  the fields divided by W, with the writer's quadrature weights) is not finite and positive; and the sanity band
  (CDX-009), a key with theta >= 90 deg whose new OutgoingPower exceeds ``WEAK_REL`` of its polarization's largest and
  whose known flux / |Re S| lies outside ``SANITY_BOUNDS`` (both ends inclusive; ``dataset_v2.sanity_band_failures``),
  every such key named in one refusal. The writer's other stops, among them a known flux below the negative dark floor
  and rho, are not judged here. 3.0 selects that band by |Re S|, where 2.0 selected it by the flux, so a 2.0 dataset
  can hold keys the 3.0 writer would have stopped on.
- Only reported, never refused: a key in the band whose flux is null (dark in 2.0, lit in 3.0, and no raw flux from
  the run manifest), whose ratio cannot be judged. After ``CONVERTED`` the command prints a ``WARNING`` block naming each such key, else one
  ``SANITY BAND`` line saying the bound holds on every key it applies to. The output is the same either way: the
  warning is printed, not recorded.
- The output is staged in ``<out>.partial`` and renamed to ``<out>`` as the last act. The source is never written.

This module holds the only reader of the 2.0 format that remains (``read_v2``, a frozen copy of the interim
comparison's reader); it shares no interim helper.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bbsim import dataset_v2
from bbsim.dataset_record import SCHEMA_VERSION_V3
from bbsim.dataset_v2 import DatasetV2Error, key_position, key_text
from bbsim.manifest import REPO_ROOT, sha256_file, write_json
from bbsim.schema import EXIT_FIELD_SLOTS, FAR_FIELD_COLUMNS, INTERCEPT_FACTOR, WAVEGUIDE_COLUMNS_V2

TOOL = "bbsim convert_dataset"
SIDECAR_SUFFIX = ".dataset.json"
PARTIAL_SUFFIX = ".partial"
# The 2.0 strings, as literals: the interim names leave the shared module (OR-062).
DEFINITION_2 = "OutgoingPower / (IngoingPower * InterceptFactor)"
NUMERATOR_2 = "exit_flux_re_s_dot_n"
# Stored power against t_flux * A I, and InterceptFactor against its key's c_k: relative agreement required.
REL_TOL = 1e-12
FLUX_FROM_MANIFEST = "manifest"
FLUX_FROM_SIDECAR = "sidecar_t_flux"
GIT_TIMEOUT_S = 30
_OUTGOING = WAVEGUIDE_COLUMNS_V2.index("OutgoingPower")
_INGOING = WAVEGUIDE_COLUMNS_V2.index("IngoingPower")
_POLARIZATIONS = (0, 1)
_SHA256 = re.compile(r"[0-9a-f]{64}")


class ConvertError(ValueError):
    """The source, the target or a manifest cannot be converted; nothing is written."""


# --- The frozen 2.0 reader -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class V2Records:
    """A 2.0 sidecar's per-key records, in the order of ``transmittance.per_key``: c_k, and per polarization t_flux,
    |Re S| (``outgoing_power_abs_re_s_w``), W (``exit_field.scale``) and the interim dark flag."""

    keys: list[tuple[float, float]]
    c_k: list[float]
    t_flux: dict[int, list[float]]
    abs_re_s: dict[int, list[float]]
    scale: dict[int, list[float]]
    dark: dict[int, list[bool]]


def _get(mapping: object, *path: str, where: str) -> Any:
    return dataset_v2.require(mapping, *path, where=where)


def _number(value: object, where: str, positive: bool = False, nonnegative: bool = False) -> float:
    number = dataset_v2.finite_number(value, where)
    if (positive and number <= 0.0) or (nonnegative and number < 0.0):
        raise ConvertError(f"{where} must be {'positive' if positive else 'non-negative'}, got {value!r}")
    return number


def _declared_keys(sidecar: Mapping, where: str) -> list[tuple[float, float]]:
    """``excitation.incident_phi_deg`` x ``incident_theta_deg``, phi outer: non-empty lists of finite numbers, no value
    repeated within ``KEY_TOL_DEG``."""
    axes = []
    for name in ("incident_phi_deg", "incident_theta_deg"):
        values = _get(sidecar, "excitation", name, where=where)
        if not isinstance(values, list) or not values:
            raise ConvertError(f"{where}: excitation.{name} must be a non-empty list, got {values!r}")
        numbers = [_number(v, f"{where} excitation.{name}") for v in values]
        ordered = sorted(numbers)
        if any(b - a <= dataset_v2.KEY_TOL_DEG for a, b in zip(ordered, ordered[1:])):
            raise ConvertError(f"{where}: excitation.{name} repeats a value: {numbers}")
        axes.append(numbers)
    return [(phi, theta) for phi in axes[0] for theta in axes[1]]


def _keyed(listed: object, at: str, declared: Sequence[tuple[float, float]]) -> list[int]:
    """The declared position of each record of a per-key list, in list order: exactly one record at each declared key
    (within ``KEY_TOL_DEG``), none outside, none repeated."""
    if not isinstance(listed, list) or not listed:
        raise ConvertError(f"{at} must be a non-empty list of per-key records, got {type(listed).__name__}")
    positions: list[int] = []
    for i, record in enumerate(listed):
        rat = f"{at}[{i}]"
        key = (_number(_get(record, "phi_deg", where=rat), f"{rat}.phi_deg"),
               _number(_get(record, "theta_deg", where=rat), f"{rat}.theta_deg"))
        k = key_position(declared, *key)
        if k is None:
            raise ConvertError(f"{rat} is at {key_text(key)}, outside the declared excitation grid")
        if k in positions:
            raise ConvertError(f"{rat} is at {key_text(key)}, a declared key that {at}[{positions.index(k)}] "
                               "already holds")
        positions.append(k)
    missing = [declared[k] for k in range(len(declared)) if k not in positions]
    if missing:
        raise ConvertError(f"{at} lacks the declared key {key_text(missing[0])} ({len(missing)} declared key(s) "
                           "missing)")
    return positions


def _two_polarizations(record: object, at: str) -> Mapping:
    pols = _get(record, "polarizations", where=at)
    if not isinstance(pols, Mapping) or set(pols) != {"0", "1"}:
        raise ConvertError(f"{at}.polarizations must hold exactly '0' and '1'")
    return pols


def read_v2(sidecar: Mapping, where: str) -> V2Records:
    """A 2.0 sidecar's ``transmittance.per_key``, ``transmittance.c_key`` and ``exit_field.scale.per_key``, checked:
    each list holds exactly one record per declared excitation key, each ``per_key`` record both polarizations, every
    number finite, c_k positive and the same in both divisor lists (to ``REL_TOL``), W positive, |Re S| non-negative,
    the dark flags booleans. Raises ``ConvertError``."""
    try:
        return _read_v2(sidecar, where)
    except DatasetV2Error as exc:
        raise ConvertError(str(exc)) from exc


def _read_v2(sidecar: Mapping, where: str) -> V2Records:
    declared = _declared_keys(sidecar, where)
    per_key = _get(sidecar, "transmittance", "per_key", where=where)
    positions = _keyed(per_key, f"{where} transmittance.per_key", declared)
    at_declared = {k: i for i, k in enumerate(positions)}       # declared position -> position in per_key
    keys: list[tuple[float, float]] = []
    c_k: list[float] = []
    t_flux: dict[int, list[float]] = {0: [], 1: []}
    abs_re_s: dict[int, list[float]] = {0: [], 1: []}
    for i, rec in enumerate(per_key):
        at = f"{where} transmittance.per_key[{i}]"
        keys.append((_number(_get(rec, "phi_deg", where=at), f"{at}.phi_deg"),
                     _number(_get(rec, "theta_deg", where=at), f"{at}.theta_deg")))
        c_k.append(_number(_get(rec, "c_k", where=at), f"{at}.c_k", positive=True))
        pols = _two_polarizations(rec, at)
        for e in _POLARIZATIONS:
            pat = f"{at}.polarizations.{e}"
            t_flux[e].append(_number(_get(pols[str(e)], "t_flux", where=pat), f"{pat}.t_flux"))
            abs_re_s[e].append(_number(_get(pols[str(e)], "outgoing_power_abs_re_s_w", where=pat),
                                       f"{pat}.outgoing_power_abs_re_s_w", nonnegative=True))

    c_key = _get(sidecar, "transmittance", "c_key", where=where)
    for i, k in enumerate(_keyed(c_key, f"{where} transmittance.c_key", declared)):
        at = f"{where} transmittance.c_key[{i}]"
        value = _number(_get(c_key[i], "c_k", where=at), f"{at}.c_k", positive=True)
        recorded = c_k[at_declared[k]]
        if abs(value - recorded) > REL_TOL * recorded:
            raise ConvertError(f"{at}.c_k {value!r} differs from transmittance.per_key's c_k {recorded!r} at "
                               f"{key_text(keys[at_declared[k]])}")

    scale = _get(sidecar, "exit_field", "scale", "per_key", where=where)
    w: dict[int, list[float]] = {e: [0.0] * len(keys) for e in _POLARIZATIONS}
    dark: dict[int, list[bool]] = {e: [False] * len(keys) for e in _POLARIZATIONS}
    for i, k in enumerate(_keyed(scale, f"{where} exit_field.scale.per_key", declared)):
        at = f"{where} exit_field.scale.per_key[{i}]"
        j = at_declared[k]
        for e in _POLARIZATIONS:
            w[e][j] = _number(_get(scale[i], f"w{e}", where=at), f"{at}.w{e}", positive=True)
            flag = _get(scale[i], f"dark{e}", where=at)
            if not isinstance(flag, bool):
                raise ConvertError(f"{at}.dark{e} must be true or false, got {flag!r}")
            dark[e][j] = flag
    return V2Records(keys, c_k, t_flux, abs_re_s, w, dark)


# --- Loading and checking the source (nothing is written here) --------------------------------------------------------

@dataclass
class _Polarization:
    directory: str                       # <stem>_Ephi=<e>
    waveguide: pd.DataFrame              # the 3.0 table
    far_field_bytes: bytes
    manifest_bytes: bytes | None         # the per-polarization copy, when the source has one


@dataclass(frozen=True)
class BandFinding:
    """A key in the 3.0 writer's sanity band whose flux is null, so its flux / |Re S| cannot be judged: its
    polarization and key. A known ratio outside the bounds is refused, never a finding."""
    ephi: int
    key: tuple[float, float]


@dataclass
class _Plan:
    stem: str
    sidecar: dict                        # the 3.0 sidecar, ``files`` waveguide entries still to be set
    polarizations: dict[int, _Polarization]
    band: list[BandFinding]              # null-flux keys in the band: reported by ``main``, never written


def _is_major_2(version: object) -> bool:
    return isinstance(version, str) and (version == "2" or version.startswith("2."))


def _plain_stem(stem: str) -> bool:
    return bool(stem) and stem not in (".", "..") and Path(stem).name == stem and "/" not in stem and "\\" not in stem


def _find_sidecar(source: Path, stem: str | None) -> tuple[str, Path, bool]:
    """(stem, sidecar path, whether the folder holds several sidecars)."""
    found = sorted(p for p in source.glob(f"*{SIDECAR_SUFFIX}") if p.is_file())
    if stem is None:
        if not found:
            raise ConvertError(f"{source} holds no {SIDECAR_SUFFIX} sidecar")
        if len(found) > 1:
            raise ConvertError(f"{source} holds {len(found)} dataset sidecars "
                               f"({', '.join(p.name for p in found)}): name one with --stem")
        path = found[0]
        stem = path.name[:-len(SIDECAR_SUFFIX)]
    else:
        if not _plain_stem(stem):
            raise ConvertError(f"--stem {stem!r} is not a plain basename")
        path = source / f"{stem}{SIDECAR_SUFFIX}"
        if not path.is_file():
            raise ConvertError(f"--stem {stem!r}: {path} does not exist")
    for e in _POLARIZATIONS:
        if not (source / f"{stem}_Ephi={e}").is_dir():
            raise ConvertError(f"{source / f'{stem}_Ephi={e}'} is not a directory: a dataset is a sidecar beside "
                               "its two Ephi directories")
    return stem, path, len(found) > 1


def _read_checked(path: Path, entry: object, rel: str, where: str) -> bytes:
    """The bytes of a file listed in the sidecar's ``files``, refused unless sha256 and bytes are the entry's."""
    if not isinstance(entry, Mapping):
        raise ConvertError(f"{where}: files[{rel!r}] must be an object")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if entry.get("sha256") != digest:
        raise ConvertError(f"{where}: {rel} has sha256 {digest}, but files records {entry.get('sha256')!r}")
    if entry.get("bytes") != len(data):
        raise ConvertError(f"{where}: {rel} has {len(data)} bytes, but files records {entry.get('bytes')!r}")
    return data


def _parse_table(data: bytes, rel: str, entry: Mapping, columns: list[str], where: str) -> pd.DataFrame:
    try:
        table = pd.read_csv(io.BytesIO(data), float_precision="round_trip")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ConvertError(f"{where}: {rel} is not a readable CSV: {exc}") from exc
    if [str(c) for c in table.columns] != list(columns):
        raise ConvertError(f"{where}: {rel} has the columns {[str(c) for c in table.columns]}, not {columns}")
    if entry.get("rows") != len(table):
        raise ConvertError(f"{where}: {rel} has {len(table)} data rows, but files records {entry.get('rows')!r}")
    for column in table.columns[1:]:                          # every column but Freq is numeric
        numbers = pd.to_numeric(table[column], errors="coerce").to_numpy(dtype=float)
        bad = np.flatnonzero(~np.isfinite(numbers))
        if bad.size:
            raise ConvertError(f"{where}: {rel} column {column} holds {bad.size} non-finite or non-numeric value(s), "
                               f"the first at data row {int(bad[0])}: {table[column].iloc[int(bad[0])]!r}")
    return table


def _check_ephi(table: pd.DataFrame, ephi: int, rel: str) -> None:
    values = sorted({float(v) for v in table["Ephi"].to_numpy(dtype=float)})
    if values != [float(ephi)]:
        raise ConvertError(f"{rel}: the Ephi column holds {values}, not {ephi} alone")


def _incoming(table: pd.DataFrame, rel: str) -> float:
    values = table.iloc[:, _INGOING].to_numpy(dtype=float)
    if not (values[0] > 0.0 and np.all(values == values[0])):
        raise ConvertError(f"{rel}: IngoingPower must be positive and the same on every row, got values from "
                           f"{float(values.min())!r} to {float(values.max())!r}")
    return float(values[0])


def _check_records(table: pd.DataFrame, records: V2Records, index: np.ndarray, ephi: int, incoming_w: float,
                   rel: str) -> None:
    """InterceptFactor against c_k, and each record interim-dark or interim-lit: dark means the flag, t_flux and every
    row's power exactly 0 and W exactly 1; lit means one stored power on every row of the key, above the flux floor,
    equal to t_flux * A I to ``REL_TOL``."""
    c = np.asarray(records.c_k, dtype=float)[index]
    f = table[INTERCEPT_FACTOR].to_numpy(dtype=float)
    bad = np.flatnonzero(~(f > 0.0) | ~(np.abs(f - c) <= REL_TOL * c))
    if bad.size:
        i = int(bad[0])
        raise ConvertError(f"{rel} at {key_text(records.keys[index[i]])}: InterceptFactor {float(f[i])!r} on data row "
                           f"{i} is not the sidecar's c_k {float(c[i])!r} (limit {REL_TOL:g} relative; "
                           f"{bad.size} row(s))")
    power = table.iloc[:, _OUTGOING].to_numpy(dtype=float)
    floor = dataset_v2.DARK_REL * incoming_w
    for k, key in enumerate(records.keys):
        at = f"{rel} at {key_text(key)}"
        rows = power[index == k]
        t_flux = records.t_flux[ephi][k]
        w = records.scale[ephi][k]
        if records.dark[ephi][k]:
            if t_flux != 0.0:
                raise ConvertError(f"{at}: dark{ephi} is true but t_flux is {t_flux!r}, not exactly 0")
            nonzero = np.flatnonzero(rows != 0.0)
            if nonzero.size:
                raise ConvertError(f"{at}: dark{ephi} is true but OutgoingPower is {float(rows[nonzero[0]])!r} on "
                                   f"{nonzero.size} of the key's {rows.size} rows, not exactly 0")
            if w != 1.0:
                raise ConvertError(f"{at}: dark{ephi} is true but w{ephi} is {w!r}, not exactly 1")
            continue
        if not np.all(rows == rows[0]):
            raise ConvertError(f"{at}: dark{ephi} is false but OutgoingPower is not one value on the key's rows "
                               f"({float(rows.min())!r} to {float(rows.max())!r})")
        stored = float(rows[0])
        if not stored > floor:
            raise ConvertError(f"{at}: dark{ephi} is false but OutgoingPower {stored!r} is not above the flux floor "
                               f"{floor!r}")
        if abs(stored - t_flux * incoming_w) > REL_TOL * stored:
            raise ConvertError(f"{at}: OutgoingPower {stored!r} is not t_flux * IngoingPower = "
                               f"{t_flux * incoming_w!r} (limit {REL_TOL:g} relative)")


def _check_ff_over_flux(sidecar: Mapping, declared: Sequence[tuple[float, float]], where: str) -> None:
    listed = _get(sidecar, "far_field", "ff_over_flux", where=where)
    at = f"{where} far_field.ff_over_flux"
    _keyed(listed, at, declared)
    for i, record in enumerate(listed):
        pols = _two_polarizations(record, f"{at}[{i}]")
        for e in _POLARIZATIONS:
            if pols[str(e)] is not None:
                _number(pols[str(e)], f"{at}[{i}].polarizations.{e}")


def _check_lit_norms(table: pd.DataFrame, fields: np.ndarray, index: np.ndarray, records: V2Records, ephi: int,
                     incoming_w: float, shape: str, grid: object, rel: str) -> None:
    """The 3.0 writer's stop on a lit record (OR-062): at every key lit by |Re S| in 3.0, the weighted tangential field
    norm sum w |E_t|^2 of the fields divided by W must be finite and positive. The weights are the writer's: trapezoid
    by each point's node on the declared lattice for a rectangle (``dataset_v2.node_weights``), 1 for a disc."""
    for k, key in enumerate(records.keys):
        absolute = records.abs_re_s[ephi][k]
        if dataset_v2.is_dark(absolute, incoming_w):
            continue
        rows = np.flatnonzero(index == k)
        if shape == "rectangle":
            try:
                weights = dataset_v2.node_weights(table["Y"].to_numpy(dtype=float)[rows],
                                                  table["Z"].to_numpy(dtype=float)[rows], grid)
            except DatasetV2Error as exc:
                raise ConvertError(f"{rel} at {key_text(key)}: {exc}") from exc
        else:
            weights = np.ones(rows.size)
        with np.errstate(over="ignore", invalid="ignore"):   # a norm that overflows is refused below
            norm = float(np.sum(weights * np.sum(np.abs(dataset_v2.tangential(fields[rows])) ** 2, axis=1)))
        if not (np.isfinite(norm) and norm > 0.0):
            raise ConvertError(f"Ephi={ephi} at {key_text(key)}: the weighted tangential field norm of the fields "
                               f"divided by W is {norm!r} for a record lit by |Re S| ({absolute!r} W): it must be "
                               "finite and positive")


def _manifest_candidates(source: Path, stem: str, several: bool, explicit: Path | None) -> list[tuple[str, Path]]:
    """Every manifest that is supplied or would be copied, in the order they are tried for the flux."""
    out: list[tuple[str, Path]] = []
    if explicit is not None:
        if not Path(explicit).is_file():
            raise ConvertError(f"the --manifest file {explicit} does not exist")
        out.append((f"the --manifest file {explicit}", Path(explicit)))
    elif not several and (source / "manifest.json").is_file():
        out.append((f"the job manifest {source / 'manifest.json'}", source / "manifest.json"))
    for e in _POLARIZATIONS:
        copy_path = source / f"{stem}_Ephi={e}" / "manifest.json"
        if copy_path.is_file():
            out.append((f"the copy {stem}_Ephi={e}/manifest.json", copy_path))
    return out


def _raw_flux(manifest: Mapping, declared: Sequence[tuple[float, float]], keys: Sequence[tuple[float, float]],
              label: str) -> dict[int, list[float]] | None:
    """The signed raw flux per polarization, in ``keys``' order, from ``exit_field.raw_powers_per_key``; None when the
    manifest has no such list; a present list that is not exactly one record per declared key with both
    polarizations and a finite flux each is refused."""
    exit_field = manifest.get("exit_field")
    if not isinstance(exit_field, Mapping) or "raw_powers_per_key" not in exit_field:
        return None
    listed = exit_field["raw_powers_per_key"]
    at = f"{label}: exit_field.raw_powers_per_key"
    positions = _keyed(listed, at, declared)
    flux: dict[int, list[float]] = {e: [0.0] * len(keys) for e in _POLARIZATIONS}
    for i, k in enumerate(positions):
        j = key_position(keys, *declared[k])
        pols = _two_polarizations(listed[i], f"{at}[{i}]")
        for e in _POLARIZATIONS:
            pat = f"{at}[{i}].polarizations.{e}"
            flux[e][j] = _number(_get(pols[str(e)], "exit_flux_re_s_dot_n_w", where=pat),
                                 f"{pat}.exit_flux_re_s_dot_n_w")
    return flux


def _git_commit() -> str | None:
    """The HEAD of the checkout holding this module, or None when it cannot be read."""
    try:
        run = subprocess.run(["git", "-C", str(REPO_ROOT), "--no-optional-locks", "rev-parse", "--verify", "HEAD"],
                             capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    commit = run.stdout.strip()
    return commit if run.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) else None


def _load(source: Path, stem: str | None, manifest: Path | None) -> _Plan:
    stem, sidecar_file, several = _find_sidecar(source, stem)
    where = f"the sidecar {sidecar_file}"
    sidecar_bytes = sidecar_file.read_bytes()
    try:
        sidecar = json.loads(sidecar_bytes)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ConvertError(f"{where} is not readable JSON: {exc}") from exc
    if not isinstance(sidecar, dict):
        raise ConvertError(f"{where} is not a JSON object")
    version = sidecar.get("schema_version")
    if not _is_major_2(version):
        raise ConvertError(f"{where} declares schema_version {version!r}: not a 2.x dataset, which is all this "
                           "converter reads")
    for name, expected in (("definition", DEFINITION_2), ("numerator", NUMERATOR_2),
                           ("incoming", dataset_v2.TRANSMITTANCE_INCOMING)):
        value = _get(sidecar, "transmittance", name, where=where)
        if value != expected:
            raise ConvertError(f"{where}: transmittance.{name} is {value!r}, not the 2.0 {expected!r}")
    for block, expected in (("exit_field", WAVEGUIDE_COLUMNS_V2), ("far_field", FAR_FIELD_COLUMNS)):
        declared_columns = _get(sidecar, block, "columns", where=where)
        if declared_columns != list(expected):
            raise ConvertError(f"{where}: {block}.columns is {declared_columns!r}, not {list(expected)}")
    declared = _declared_keys(sidecar, where)
    records = read_v2(sidecar, where)
    _check_ff_over_flux(sidecar, declared, where)

    files = _get(sidecar, "files", where=where)
    names = {f"{stem}_Ephi={e}/{n}" for e in _POLARIZATIONS for n in ("waveguide.csv", "far_field.csv")}
    if not isinstance(files, Mapping) or set(files) != names:
        found = sorted(files) if isinstance(files, Mapping) else files
        raise ConvertError(f"{where}: files must list exactly {sorted(names)}, got {found!r}")

    tables: dict[int, pd.DataFrame] = {}
    indices: dict[int, np.ndarray] = {}
    far_bytes: dict[int, bytes] = {}
    incoming: dict[int, float] = {}
    for e in _POLARIZATIONS:
        directory = f"{stem}_Ephi={e}"
        rel_wg, rel_ff = f"{directory}/waveguide.csv", f"{directory}/far_field.csv"
        wg_bytes = _read_checked(source / rel_wg, files[rel_wg], rel_wg, where)
        far_bytes[e] = _read_checked(source / rel_ff, files[rel_ff], rel_ff, where)
        table = _parse_table(wg_bytes, rel_wg, files[rel_wg], list(WAVEGUIDE_COLUMNS_V2), where)
        far = _parse_table(far_bytes[e], rel_ff, files[rel_ff], list(FAR_FIELD_COLUMNS), where)
        _check_ephi(table, e, rel_wg)
        _check_ephi(far, e, rel_ff)
        index = dataset_v2.row_keys(table, records.keys, rel_wg)
        incoming[e] = _incoming(table, rel_wg)
        _check_records(table, records, index, e, incoming[e], rel_wg)
        tables[e], indices[e] = table, index
    if incoming[0] != incoming[1]:
        raise ConvertError(f"IngoingPower differs between the polarizations: {incoming[0]!r} and {incoming[1]!r}")
    incoming_w = incoming[0]
    declared_w = _number(_get(sidecar, "excitation", "incoming_power_w", where=where),
                         f"{where} excitation.incoming_power_w", positive=True)
    if abs(incoming_w - declared_w) > REL_TOL * declared_w:
        raise ConvertError(f"the tables' IngoingPower {incoming_w!r} W is not the sidecar's "
                           f"excitation.incoming_power_w {declared_w!r} W (limit {REL_TOL:g} relative): the tables' "
                           "A I and the sidecar's watts disagree")

    # The flux: every manifest supplied or copied must be the run's; the first with a raw list supplies it.
    recorded = _get(sidecar, "provenance", "manifest_sha256", where=where)
    if not isinstance(recorded, str) or not _SHA256.fullmatch(recorded):
        raise ConvertError(f"{where}: provenance.manifest_sha256 must be 64 hex digits, got {recorded!r}")
    manifest_bytes: dict[str, bytes] = {}
    flux: dict[int, list[float | None]] | None = None
    candidates = _manifest_candidates(source, stem, several, manifest)
    for label, path in candidates:
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != recorded:
            raise ConvertError(f"{label} has sha256 {digest}, not the sidecar's provenance.manifest_sha256 "
                               f"{recorded}: it is not this run's manifest")
        manifest_bytes[str(path)] = data
    for label, path in candidates:
        if flux is not None:
            break
        try:
            parsed = json.loads(manifest_bytes[str(path)])
        except (ValueError, UnicodeDecodeError) as exc:
            raise ConvertError(f"{label} is not readable JSON: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise ConvertError(f"{label} is not a JSON object")
        flux = _raw_flux(parsed, declared, records.keys, label)
    flux_source = FLUX_FROM_MANIFEST if flux is not None else FLUX_FROM_SIDECAR
    if flux is None:
        flux = {e: [None if records.dark[e][k] else records.t_flux[e][k] * incoming_w
                    for k in range(len(records.keys))] for e in _POLARIZATIONS}

    # A record dark by |Re S| whose known flux is above the floor contradicts itself (|flux| <= |Re S|): the 3.0 writer
    # stops on it, so the converter refuses it too (OR-062). A null flux (2.0-dark, no manifest) cannot trip it.
    floor = dataset_v2.DARK_REL * incoming_w
    for e in _POLARIZATIONS:
        for k, key in enumerate(records.keys):
            known = flux[e][k]
            if dataset_v2.is_dark(records.abs_re_s[e][k], incoming_w) and known is not None and known > floor:
                raise ConvertError(f"Ephi={e} at {key_text(key)}: the exit flux exceeds the dark floor while |Re S| "
                                   f"does not (|Re S| {records.abs_re_s[e][k]!r} W, flux {known!r} W from "
                                   f"{flux_source}, floor {floor!r} W)")

    # The new values.
    outgoing = {e: [0.0 if dataset_v2.is_dark(a, incoming_w) else a for a in records.abs_re_s[e]]
                for e in _POLARIZATIONS}
    shape = _get(sidecar, "exit_field", "cross_section", "shape", where=where)
    if shape not in dataset_v2.QUADRATURE_BY_SHAPE:
        raise ConvertError(f"{where}: exit_field.cross_section.shape {shape!r} is not one of "
                           f"{sorted(dataset_v2.QUADRATURE_BY_SHAPE)}")
    grid = (dataset_v2.declared_grid(_get(sidecar, "exit_field", "grid", where=where), f"{where} exit_field.grid")
            if shape == "rectangle" else None)
    polarizations: dict[int, _Polarization] = {}
    for e in _POLARIZATIONS:
        table, index = tables[e], indices[e]
        new = table.iloc[:, :len(dataset_v2.WAVEGUIDE_COLUMNS_V3)].copy()
        new.columns = list(dataset_v2.WAVEGUIDE_COLUMNS_V3)
        new.iloc[:, _OUTGOING] = np.asarray(outgoing[e], dtype=float)[index]
        w = np.asarray(records.scale[e], dtype=float)[index]
        with np.errstate(over="ignore"):                     # an overflow is refused below, not warned about
            fields = table.iloc[:, EXIT_FIELD_SLOTS].to_numpy(dtype=float) / w[:, None]
        if not np.all(np.isfinite(fields)):
            raise ConvertError(f"{stem}_Ephi={e}/waveguide.csv: a field value divided by its key's W is not finite")
        _check_lit_norms(table, fields, index, records, e, incoming_w, shape, grid, f"{stem}_Ephi={e}/waveguide.csv")
        for j, position in enumerate(range(EXIT_FIELD_SLOTS.start, EXIT_FIELD_SLOTS.stop)):
            new[new.columns[position]] = fields[:, j]
        copy_path = source / f"{stem}_Ephi={e}" / "manifest.json"
        polarizations[e] = _Polarization(f"{stem}_Ephi={e}", new, far_bytes[e],
                                         manifest_bytes.get(str(copy_path)))

    # The 3.0 writer's sanity band on what is written (CDX-009, OR-062): a key in the band whose known flux / |Re S| is
    # outside the bounds refuses, as the writer stops on it, every such key named; a key in the band whose flux is null
    # cannot be judged and is reported by ``main``. A dark record is stored 0, off the band.
    thetas = [theta for _, theta in records.keys]
    band: list[BandFinding] = []
    outside: list[str] = []
    for e in _POLARIZATIONS:
        ratios = [None if flux[e][k] is None or outgoing[e][k] == 0.0
                  else dataset_v2.sanity_ratio(flux[e][k], records.abs_re_s[e][k], incoming_w)
                  for k in range(len(records.keys))]
        for k in dataset_v2.sanity_band_failures(thetas, outgoing[e], ratios):
            if ratios[k] is None:
                band.append(BandFinding(e, records.keys[k]))
            else:
                outside.append(f"Ephi={e} at {key_text(records.keys[k])}: flux / |Re S| = {ratios[k]!r}")
    if outside:
        lo, hi = dataset_v2.SANITY_BOUNDS
        raise ConvertError(f"the 3.0 writer stops on flux / |Re S| outside [{lo}, {hi}] {_band_keys()} (CDX-009): "
                           + "; ".join(outside))

    new_sidecar = copy.deepcopy(sidecar)
    new_sidecar["schema_version"] = SCHEMA_VERSION_V3
    new_sidecar["transmittance"] = {
        "definition": dataset_v2.TRANSMITTANCE_DEFINITION_V3,
        "numerator": dataset_v2.TRANSMITTANCE_NUMERATOR_V3,
        "incoming": dataset_v2.TRANSMITTANCE_INCOMING,
        "per_key": [{"phi_deg": sidecar["transmittance"]["per_key"][k]["phi_deg"],
                     "theta_deg": sidecar["transmittance"]["per_key"][k]["theta_deg"],
                     "polarizations": {str(e): {"t": outgoing[e][k] / incoming_w,
                                                "dark": dataset_v2.is_dark(records.abs_re_s[e][k], incoming_w),
                                                "exit_flux_re_s_dot_n_w": flux[e][k]}
                                       for e in _POLARIZATIONS}}
                    for k in range(len(records.keys))],
    }
    new_sidecar["exit_field"]["columns"] = list(dataset_v2.WAVEGUIDE_COLUMNS_V3)
    del new_sidecar["exit_field"]["scale"]
    new_sidecar["provenance"]["converted_from"] = {
        "schema_version": version,
        "sidecar_sha256": hashlib.sha256(sidecar_bytes).hexdigest(),
        "tool": TOOL,
        "git_commit": _git_commit(),
        "flux_source": flux_source,
    }
    return _Plan(stem, new_sidecar, polarizations, band)


# --- Writing --------------------------------------------------------------------------------------------------------

def _stage_polarization(plan: _Plan, staging: Path, ephi: int) -> None:
    """One polarization's directory in the staging directory: the 3.0 ``waveguide.csv`` written as the runner writes
    it, ``far_field.csv`` and the manifest copy as the source's bytes; the sidecar's waveguide entry from the file."""
    pol = plan.polarizations[ephi]
    directory = staging / pol.directory
    directory.mkdir()
    path = directory / "waveguide.csv"
    pol.waveguide.to_csv(path, index=False)
    (directory / "far_field.csv").write_bytes(pol.far_field_bytes)
    if pol.manifest_bytes is not None:
        (directory / "manifest.json").write_bytes(pol.manifest_bytes)
    plan.sidecar["files"][f"{pol.directory}/waveguide.csv"] = {
        "sha256": sha256_file(path), "bytes": path.stat().st_size, "rows": len(pol.waveguide)}


def _check_target(source: Path, out: Path) -> Path:
    """The staging directory of ``out``, after refusing an existing target, a target inside the source, a target whose
    parent is not a directory, and an existing staging directory."""
    partial = out.with_name(out.name + PARTIAL_SUFFIX)
    if out.exists() or out.is_symlink():
        raise ConvertError(f"the target {out} already exists: the converter writes only a new directory")
    resolved, root = out.resolve(), source.resolve()
    if resolved == root or root in resolved.parents:
        raise ConvertError(f"the target {out} is inside the source {source}")
    if not out.parent.is_dir():
        raise ConvertError(f"the target's parent {out.parent} is not a directory: create it first")
    if partial.exists() or partial.is_symlink():
        raise ConvertError(f"the staging directory {partial} already exists: another conversion may be running, or "
                           "one was interrupted; remove it by hand once it is not in use")
    return partial


def convert(source: Path, out: Path, *, stem: str | None = None, manifest: Path | None = None) -> Path:
    """Convert the 2.0 dataset in ``source`` (its only sidecar, or ``stem``'s) into a new 3.0 dataset ``out`` and
    return the new sidecar's path. Raises ``ConvertError`` with nothing written; a failure while staging removes only
    the staging directory this call created. A key in the 3.0 writer's sanity band whose known flux / |Re S| is
    outside the bounds is refused; one whose flux is null is not, and ``main`` prints it."""
    return _convert(source, out, stem=stem, manifest=manifest)[0]


def _convert(source: Path, out: Path, *, stem: str | None, manifest: Path | None) -> tuple[Path, list[BandFinding]]:
    """``convert``, also returning the sanity band's null-flux findings on what was written."""
    source, out = Path(source), Path(out)
    try:
        if not source.is_dir():
            raise ConvertError(f"the source {source} is not a directory")
        partial = _check_target(source, out)
        plan = _load(source, stem, None if manifest is None else Path(manifest))
    except ConvertError:
        raise
    except (DatasetV2Error, OSError, ValueError, ArithmeticError) as exc:   # a JSON integer beyond float range too
        raise ConvertError(f"{type(exc).__name__}: {exc}" if isinstance(exc, ArithmeticError) else str(exc)) from exc
    try:
        os.mkdir(partial)
    except FileExistsError as exc:
        raise ConvertError(f"the staging directory {partial} already exists: another conversion may be running") \
            from exc
    except OSError as exc:
        raise ConvertError(f"the staging directory {partial} cannot be made: {exc}") from exc
    try:
        for e in _POLARIZATIONS:
            _stage_polarization(plan, partial, e)
        sidecar_path = partial / f"{plan.stem}{SIDECAR_SUFFIX}"
        write_json(sidecar_path, plan.sidecar)
        if out.exists() or out.is_symlink():
            raise ConvertError(f"the target {out} already exists: it appeared while the conversion was staged")
        os.rename(partial, out)
    except BaseException as exc:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(exc, OSError):
            raise ConvertError(f"writing {partial} failed: {exc}") from exc
        raise
    return out / f"{plan.stem}{SIDECAR_SUFFIX}", plan.band


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bbsim.convert_dataset",
                                     description="Convert one 2.0 dataset on disk into a 3.0 dataset (no AEDT).")
    parser.add_argument("--source", required=True, type=Path, help="the folder holding the 2.0 dataset")
    parser.add_argument("--out", required=True, type=Path, help="the new folder to write; must not exist")
    parser.add_argument("--stem", help="the dataset to convert when the source holds several sidecars")
    parser.add_argument("--manifest", type=Path, help="the run's job manifest, checked against the sidecar")
    args = parser.parse_args(argv)
    try:
        path, band = _convert(args.source, args.out, stem=args.stem, manifest=args.manifest)
    except ConvertError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    print(f"CONVERTED {path}")
    for line in band_report(band):
        print(line)
    return 0


def _band_keys() -> str:
    """The keys the 3.0 writer's sanity band applies to, in words."""
    return (f"where theta >= 90 deg and the stored OutgoingPower exceeds {dataset_v2.WEAK_REL:g} of its "
            "polarization's largest")


def band_report(band: Sequence[BandFinding]) -> list[str]:
    """The lines ``main`` prints after ``CONVERTED``: one line when the 3.0 writer's sanity band holds on every key it
    applies to, else a block beginning ``WARNING`` that names each key whose flux is null, so its flux / |Re S| is
    unknown. A known ratio outside the bounds never reaches here: the conversion refuses it."""
    lo, hi = dataset_v2.SANITY_BOUNDS
    bounds = f"[{lo}, {hi}]"
    if not band:
        return [f"SANITY BAND: the 3.0 writer's bound holds on every key it applies to (flux / |Re S| in {bounds} "
                f"{_band_keys()})"]
    lines = [f"WARNING: the 3.0 writer would have stopped this dataset: flux / |Re S| is unknown (the flux is null) on "
             f"{len(band)} key(s) {_band_keys()} (CDX-009). The dataset is converted as it is and records nothing of "
             "this; judge these keys before it is used:"]
    for finding in band:
        lines.append(f"  Ephi={finding.ephi} at {key_text(finding.key)}: flux unknown (null: the record was dark in "
                     f"2.0, so its signed flux within the floor was not kept), so flux / |Re S| cannot be shown to "
                     f"lie in {bounds}")
    return lines


if __name__ == "__main__":
    sys.exit(main())
