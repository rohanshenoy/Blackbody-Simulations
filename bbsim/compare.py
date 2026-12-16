"""Compare a candidate export dataset directory against a reference one.

Schema, keys, grids and IngoingPower must match; transmission must agree within
tolerance; field distributions are reported (warning only) because solver
versions differ.

Two dataset schemas are read, 1.0 and 3.0 (OR-062). A directory's schema comes from the dataset sidecar beside it
(``<stem>.dataset.json`` next to ``<stem>_Ephi=<n>``, as a job root and an assembled tree hold it), else from its
waveguide.csv column list (``dataset_schema``); anything else fails a check and is never guessed. The 3.0 labels are the
1.0 labels in another order, so a table carrying them is read only with its sidecar. A 2.x dataset (its sidecar, or the
16-column 2.0 header, ``schema.WAVEGUIDE_COLUMNS_V2``) is refused, and the refusal names the converter: it is converted
to 3.0 first (``python -m bbsim.convert_dataset``), never read as it is.

On both schemas T = OutgoingPower / IngoingPower per key, and the six exit-field values are compared by position with
no factor (a 3.0 table stores the fields as exported).

- Two 1.0 directories are compared as before.
- Two 3.0 directories are compared natively, the fields taken by slot.
- A 3.0 directory against a 1.0 one is compared through the 3.0 side's ``raw_view`` (the 1.0 labels over the unchanged
  positions), and the result is marked ``mixed_schema``. A 3.0 dark record (OutgoingPower exactly 0) against a 1.0 T at
  or above ``t_noise_floor`` fails, whatever the tolerances.

Two gates come before any value is compared, and before any shared-key selection. Every numeric column of every table
must hold finite numbers (CDX-030): a NaN, an infinity or a non-numeric entry fails the comparison and is named by
table, column, row and key, instead of leaving a perfect-match default in a metric. And every 3.0 table must agree with
its sidecar's records (``dataset_v2.records``): every row at a declared key and every key with rows, one polarization,
IngoingPower finite and positive, every lit record's OutgoingPower constant within its key and equal to t * IngoingPower
to ``POWER_REL``, and every dark record's OutgoingPower exactly 0 on every row of its key (OR-038). Its far-field table
too holds the directory's one polarization, every row at a declared key and every key with rows (``far_field.records``).
A contradiction fails the comparison, naming key, polarization and value; T is never repaired. Exit fields of a 3.0 table are read by
position, never by label (HF-038).
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bbsim import dataset_v2
from bbsim.dataset_v2 import CONVERT_COMMAND, WAVEGUIDE_COLUMNS_V3, DatasetV2Error, key_text
from bbsim.extract import ExitGrid
from bbsim.schema import (EXIT_FIELD_SLOTS, FAR_FIELD_COLUMNS, INTERCEPT_FACTOR, KEY_COLUMNS, WAVEGUIDE_COLUMNS,
                          WAVEGUIDE_COLUMNS_V2)

SCHEMA_1, SCHEMA_3 = "1.0", "3.0"
_COLUMNS_BY_SCHEMA = {SCHEMA_1: list(WAVEGUIDE_COLUMNS), SCHEMA_3: list(WAVEGUIDE_COLUMNS_V3)}
SIDECAR_SUFFIX = ".dataset.json"
_EPHI_DIR = re.compile(r"^(?P<stem>.+)_Ephi=(?P<ephi>[0-9]+)$")
_OUTGOING = WAVEGUIDE_COLUMNS_V3.index("OutgoingPower")      # the same position in 1.0
_INGOING = WAVEGUIDE_COLUMNS_V3.index("IngoingPower")
POWER_REL = 1e-12      # a lit 3.0 record's OutgoingPower against its sidecar's t * IngoingPower (OR-062)
MAX_LISTED = 5


class ComparisonInputError(ValueError):
    """An input the comparison cannot read under either schema: it fails a check, it is never guessed."""


@dataclass(frozen=True)
class Tolerances:
    coord_m: float = 1e-9
    angle_deg: float = 1e-6
    ingoing_rel: float = 1e-9
    t_atol: float = 1e-3   # reference T at 45-degree incidence is 0.012-0.13; 0.01 would hide 80 % errors there
    t_rtol: float = 0.05
    t_noise_floor: float = 1e-6
    corr_warn: float = 0.95
    rho_atol: float = 0.05         # paired-polarization overlap Re rho; a relative sign flip moves it by about 2
    pair_dark_ratio: float = 1e-3  # a key whose weaker polarization carries less than this fraction of the
                                   # stronger one's T has no meaningful rho (cut-off polarization)
    pair_lit_ratio: float = 1e-2   # above this fraction both polarizations are lit; in between a key is not judged
                                   # for rho, so two solves straddling one threshold near a cutoff do not fail.
                                   # Legacy 500 GHz margins: lit keys >= 0.945, dark keys <= 1.9e-8.


@dataclass
class Check:
    name: str
    passed: bool
    severity: str  # "fail" | "warn" | "info"
    detail: str
    values: dict = field(default_factory=dict)


@dataclass
class ComparisonResult:
    candidate: str
    reference: str
    checks: list[Check]
    tolerances: dict = field(default_factory=dict)
    mixed_schema: bool = False     # a 3.0 side compared through its raw view against a 1.0 side
    schemas: dict = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks if c.severity == "fail")

    def to_dict(self) -> dict:
        return {"candidate": self.candidate, "reference": self.reference, "passed": self.passed,
                "mixed_schema": self.mixed_schema, "schemas": dict(self.schemas),
                "tolerances": dict(self.tolerances), "checks": [asdict(c) for c in self.checks]}

    def format_table(self) -> str:
        tol = " ".join(f"{k}={v}" for k, v in self.tolerances.items())
        lines = [f"candidate: {self.candidate}", f"reference: {self.reference}"]
        if self.schemas:
            lines.append("schemas: " + ", ".join(f"{k} {v}" for k, v in self.schemas.items())
                         + (" (mixed: the 3.0 side is read under the 1.0 labels)" if self.mixed_schema else ""))
        lines += [f"tolerances: {tol}", ""]
        for c in self.checks:
            status = "PASS" if c.passed else ("FAIL" if c.severity == "fail" else "WARN")
            if c.values.get("verdict") == "not judged":         # the pointwise row (CDX-026): skipped, not agreed
                status = "SKIP"
            lines.append(f"{status:4} {c.name:26} {c.detail}")
        lines += ["", "RESULT: " + ("PASS" if self.passed else "FAIL")]
        return "\n".join(lines)


# --- Which schema a directory holds ----------------------------------------------------------------------------------

def sidecar_path(directory: Path) -> Path | None:
    """The dataset sidecar of a dataset directory, or None: ``<stem>.dataset.json`` beside ``<stem>_Ephi=<n>``, where
    the runner writes it in a job root and the assembly copies it into a tree."""
    d = Path(directory)
    match = _EPHI_DIR.match(d.name)
    if match is None:
        return None
    path = d.parent / f"{match['stem']}{SIDECAR_SUFFIX}"
    return path if path.is_file() else None


def _header(directory: Path) -> list[str]:
    path = Path(directory) / "waveguide.csv"
    try:
        return [str(c) for c in pd.read_csv(path, nrows=0).columns]
    except (OSError, ValueError) as exc:
        raise ComparisonInputError(f"{path} is unreadable: {exc}") from exc


def _read_table(path: Path) -> pd.DataFrame:
    try:
        return pd.read_csv(path)
    except (OSError, ValueError) as exc:
        raise ComparisonInputError(f"{path} is unreadable: {exc}") from exc


def _read_sidecar(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ComparisonInputError(f"the sidecar {path} is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise ComparisonInputError(f"the sidecar {path} is not a JSON object")
    return data


def _is_major(version: object, major: int) -> bool:
    """A version string of the family ``major``: "3" or "3.<anything>"."""
    return isinstance(version, str) and (version == str(major) or version.startswith(f"{major}."))


def _interim(what: str) -> ComparisonInputError:
    return ComparisonInputError(f"{what}: the interim 2.x format is read by no checker; convert the dataset to 3.0 "
                                f"first with {CONVERT_COMMAND}")


def _refuse_interim(sidecar: Mapping | None, source: object) -> None:
    """Refuse a sidecar declaring a 2.x schema_version (OR-062), naming the converter."""
    declared = sidecar.get("schema_version") if isinstance(sidecar, Mapping) else None
    if _is_major(declared, 2):
        raise _interim(f"the sidecar {source} declares schema_version {declared!r}")


def _refuse_interim_header(columns: list[str], table: object) -> None:
    """Refuse the 16-column 2.0 header, ``schema.WAVEGUIDE_COLUMNS_V2`` (OR-062), naming the converter."""
    if list(columns) == list(WAVEGUIDE_COLUMNS_V2):
        raise _interim(f"{table} carries the 16 columns of 2.0, ending in {INTERCEPT_FACTOR}")


def _schema(header: list[str], sidecar: Mapping | None, table: object, source: object) -> str:
    """The schema, "1.0" or "3.0", of a table whose header is ``header``, read with ``sidecar`` (None when there is
    none). In this order: a 2.x sidecar and the 2.0 header are refused naming the converter; a table without a sidecar
    is 1.0 by its header, and a 3.0 header without one is refused (its labels are the 1.0 labels in another order); a
    sidecar's ``schema_version`` must be "1.0" or 3.x and the header that schema's column list. Raises
    ``ComparisonInputError``."""
    _refuse_interim(sidecar, source)
    _refuse_interim_header(header, table)
    by_header = next((v for v, columns in _COLUMNS_BY_SCHEMA.items() if header == columns), None)
    if sidecar is None:
        if by_header == SCHEMA_3:
            raise ComparisonInputError(f"{table} carries the 3.0 column list and no dataset sidecar is beside it: a 3.0 "
                                       "table is read only with its sidecar (its records' t and dark flags)")
        if by_header is None:
            raise ComparisonInputError(f"{table} carries neither the 1.0 nor the 3.0 column list and no dataset "
                                       f"sidecar declares its schema: {header}")
        return by_header
    declared = sidecar.get("schema_version")
    if declared == SCHEMA_1:
        version = SCHEMA_1
    elif _is_major(declared, 3):
        version = SCHEMA_3
    else:
        raise ComparisonInputError(f"the sidecar {source} declares schema_version {declared!r}: expected "
                                   f"{SCHEMA_1!r} or 3.x")
    if by_header != version:
        found = f"the {by_header} column list" if by_header else f"neither column list ({header})"
        raise ComparisonInputError(f"the sidecar {source} declares schema {declared} but {table} carries {found}")
    return version


def _resolve(directory: Path) -> tuple[str, dict | None, Path | None]:
    """(schema, sidecar or None, sidecar path or None) of one dataset directory; see ``dataset_schema``."""
    d = Path(directory)
    header = _header(d)
    path = sidecar_path(d)
    sidecar = _read_sidecar(path) if path is not None else None
    return _schema(header, sidecar, d / "waveguide.csv", path), sidecar, path


def dataset_schema(directory: Path) -> str:
    """The schema of a dataset directory, "1.0" or "3.0": the ``schema_version`` of the dataset sidecar beside it when
    there is one ("1.0", or "3" or "3.x"), else "1.0" when its waveguide.csv carries the 1.0 column list.

    Raises ``ComparisonInputError`` for anything else: a 2.x sidecar or the 16-column 2.0 header (the message ends by
    naming the converter, before any other problem is reported), the 3.0 column list without a sidecar, an unknown
    version, a header that is neither list, or a sidecar that the header contradicts. The comparisons turn that into a
    failing check; the schema is never guessed.
    """
    return _resolve(directory)[0]


def _schema_check(name: str, problems: list[str], versions: dict[str, str], mixed: bool) -> Check:
    if problems:
        detail = "; ".join(problems)
    else:
        detail = f"candidate {versions['candidate']}, reference {versions['reference']}"
        if mixed:
            detail += ": mixed, the 3.0 side is read under the 1.0 labels"
        elif versions["candidate"] == SCHEMA_3:
            detail += ": native schema-3 comparison"
    return Check(name, not problems, "fail", detail,
                 {"schemas": dict(versions), "mixed_schema": mixed, "failures": list(problems)})


def _listing(name: str, problems: list[str], ok_detail: str, values: dict | None = None) -> Check:
    """A fail-severity check listing its first problems, or ``ok_detail`` when there are none."""
    if problems:
        more = f"; and {len(problems) - MAX_LISTED} more" if len(problems) > MAX_LISTED else ""
        detail = f"{len(problems)} problem(s): " + "; ".join(problems[:MAX_LISTED]) + more
    else:
        detail = ok_detail
    return Check(name, not problems, "fail", detail, {**(values or {}), "failures": list(problems)})


# --- CDX-030: every numeric value finite, before anything is compared -------------------------------------------------

def _shown(value: object) -> str:
    if isinstance(value, str):
        return repr(value)
    try:
        return repr(float(value))                              # nan, inf, -inf, without numpy's type wrapper
    except (TypeError, ValueError):
        return repr(value)


def _key_at(df: pd.DataFrame, i: int) -> str:
    try:
        return f", at {key_text((float(df[KEY_COLUMNS[0]].iloc[i]), float(df[KEY_COLUMNS[1]].iloc[i])))}"
    except (KeyError, IndexError, TypeError, ValueError):
        return ""


def _non_finite(where: str, df: pd.DataFrame) -> list[str]:
    """One message per numeric column (every column but Freq) holding a NaN, an infinity or a non-number."""
    problems = []
    for column in df.columns:
        if column == "Freq":
            continue
        numbers = pd.to_numeric(df[column], errors="coerce").to_numpy(dtype=float)
        bad = ~np.isfinite(numbers)
        if bad.any():
            i = int(np.flatnonzero(bad)[0])
            problems.append(f"{where} column {column}: {int(bad.sum())} non-finite or non-numeric value(s), the first "
                            f"at data row {i}{_key_at(df, i)}: {_shown(df[column].iloc[i])}")
    return problems


def _check_finite(name: str, tables: list[tuple[str, pd.DataFrame]]) -> Check:
    problems = [p for where, df in tables for p in _non_finite(where, df)]
    return _listing(name, problems, "every numeric value is finite")


# --- Schema 3: the sidecar's per-key records, the power pair and the dark rule (OR-062, OR-038) ----------------------

def _get(mapping: object, *path: str, where: str) -> Any:
    try:
        return dataset_v2.require(mapping, *path, where=where)
    except DatasetV2Error as exc:
        raise ComparisonInputError(str(exc)) from exc


def _records(sidecar: Mapping, where: str) -> dataset_v2.Records:
    """``dataset_v2.records``, refused as this module refuses (a 2.x sidecar's message ends naming the converter)."""
    try:
        return dataset_v2.records(sidecar, where)
    except DatasetV2Error as exc:
        raise ComparisonInputError(str(exc)) from exc


def _row_index(df: pd.DataFrame, records: dataset_v2.Records, where: str) -> np.ndarray:
    """``dataset_v2.row_keys`` against the sidecar's keys: every row at one declared key, every key with rows."""
    try:
        return dataset_v2.row_keys(df, records.keys, where)
    except DatasetV2Error as exc:
        raise ComparisonInputError(str(exc)) from exc


def _ephi_of(df: pd.DataFrame, directory: Path | None, where: str) -> int:
    """The one polarization a table holds; a directory named ``..._Ephi=<n>`` must hold that one (BBRsim reads the
    polarization from the name)."""
    values = sorted({float(v) for v in df["Ephi"].to_numpy(dtype=float)})
    if len(values) != 1 or values[0] not in (0.0, 1.0):
        raise ComparisonInputError(f"{where}: the Ephi column holds {values}, not one polarization 0 or 1")
    ephi = int(values[0])
    match = _EPHI_DIR.match(Path(directory).name) if directory is not None else None
    if match is not None and int(match["ephi"]) != ephi:
        raise ComparisonInputError(f"{where}: the directory is named for Ephi={match['ephi']} but its table holds "
                                   f"Ephi={ephi}")
    return ephi


def _dark_keys(records: dataset_v2.Records, ephi: int) -> list[tuple[float, float]]:
    return [key for k, key in enumerate(records.keys) if records.dark[ephi][k]]


def key_power_problems(outgoing: np.ndarray, incoming: np.ndarray, records: dataset_v2.Records, index: np.ndarray,
                       ephi: int, where: str) -> dict[tuple[int, int], str]:
    """The one rule for a 3.0 table's power pair (OR-038, OR-062), per record key: ``(k, ephi)`` -> why the rows of
    ``records.keys[k]`` (``index == k``) contradict it, in key order, at most one message per key, nothing repaired.

    On every row of the key IngoingPower is finite and positive. A dark record (t exactly 0, which
    ``dataset_v2.records`` enforces) needs OutgoingPower exactly 0 on every row. A lit record needs OutgoingPower
    finite and positive, the same on every row of the key and equal to the sidecar's t * IngoingPower to
    ``POWER_REL``. Each message names ``where``, the polarization, the key, the data row and the values. A key with no
    rows is not judged here (``dataset_v2.row_keys`` refuses it)."""
    outgoing = np.asarray(outgoing, dtype=float)
    incoming = np.asarray(incoming, dtype=float)
    problems: dict[tuple[int, int], str] = {}
    for k, key in enumerate(records.keys):
        rows = np.flatnonzero(index == k)
        if not rows.size:
            continue
        at = f"{where} Ephi={ephi} at {key_text(key)}"
        out, inn = outgoing[rows], incoming[rows]
        bad = np.flatnonzero(~(np.isfinite(inn) & (inn > 0.0)))
        if bad.size:
            j = int(bad[0])
            problems[(k, ephi)] = (f"{at}: IngoingPower {float(inn[j])!r} on data row {int(rows[j])} must be finite "
                                   f"and positive ({bad.size} row(s))")
            continue
        if records.dark[ephi][k]:
            nonzero = np.flatnonzero(out != 0.0)
            if nonzero.size:
                j = int(nonzero[0])
                problems[(k, ephi)] = (f"{at}: dark{ephi} is true but OutgoingPower is {float(out[j])!r} on data row "
                                       f"{int(rows[j])} (row {j + 1} of the key's {rows.size}; {nonzero.size} "
                                       "nonzero), not exactly 0")
            continue
        bad = np.flatnonzero(~(np.isfinite(out) & (out > 0.0)))
        if bad.size:
            j = int(bad[0])
            problems[(k, ephi)] = (f"{at}: the record is lit but OutgoingPower is {float(out[j])!r} on data row "
                                   f"{int(rows[j])}: it must be finite and positive")
            continue
        varies = np.flatnonzero(out != out[0])
        if varies.size:
            j = int(varies[0])
            problems[(k, ephi)] = (f"{at}: OutgoingPower varies within the key, {float(out[0])!r} on data row "
                                   f"{int(rows[0])} and {float(out[j])!r} on data row {int(rows[j])} "
                                   f"({varies.size} row(s) differ)")
            continue
        t = records.t[ephi][k]
        expected = t * inn
        rel = np.abs(out - expected) / expected
        off = np.flatnonzero(~(rel <= POWER_REL))
        if off.size:
            j = int(off[0])
            problems[(k, ephi)] = (f"{at}: OutgoingPower {float(out[j])!r} on data row {int(rows[j])} is not the "
                                   f"sidecar's t * IngoingPower = {t!r} * {float(inn[j])!r} = "
                                   f"{float(expected[j])!r} (relative difference {float(rel[j]):.3g}, limit "
                                   f"{POWER_REL:g})")
    return problems


def _table_power_problems(df: pd.DataFrame, records: dataset_v2.Records, index: np.ndarray, ephi: int,
                          where: str) -> dict[tuple[int, int], str]:
    return key_power_problems(df.iloc[:, _OUTGOING].to_numpy(dtype=float), df.iloc[:, _INGOING].to_numpy(dtype=float),
                              records, index, ephi, where)


def _dark_contradictions(df: pd.DataFrame, records: dataset_v2.Records, index: np.ndarray, ephi: int,
                         where: str) -> list[str]:
    """OR-038: ``key_power_problems``' messages at dark records (a dark record needs OutgoingPower exactly 0 on every
    row of its key), one per contradiction; nothing is repaired."""
    return [problem for (k, _), problem in _table_power_problems(df, records, index, ephi, where).items()
            if records.dark[ephi][k]]


def _lit_powers(df: pd.DataFrame, records: dataset_v2.Records, index: np.ndarray, ephi: int, where: str) -> None:
    """IngoingPower finite and positive on every row; then ``key_power_problems``' first problem at a lit record
    (OutgoingPower finite, positive, constant within its key and equal to the sidecar's t * IngoingPower to
    ``POWER_REL``, OR-062). ``ComparisonInputError`` on the first contradiction, naming key, polarization, row and
    values."""
    incoming = df.iloc[:, _INGOING].to_numpy(dtype=float)
    bad = np.flatnonzero(~(np.isfinite(incoming) & (incoming > 0.0)))
    if bad.size:
        i = int(bad[0])
        raise ComparisonInputError(f"{where} Ephi={ephi} at {key_text(records.keys[index[i]])}: IngoingPower "
                                   f"{float(incoming[i])!r} on data row {i} must be finite and positive "
                                   f"({bad.size} row(s))")
    for (k, _), problem in _table_power_problems(df, records, index, ephi, where).items():
        if not records.dark[ephi][k]:
            raise ComparisonInputError(problem)


def _declared_lattice(sidecar: Mapping, where: str) -> tuple[str, ExitGrid]:
    """The exit cross-section's shape and the declared lattice (``dataset_v2.declared_grid``, the parser the re-export
    acceptance uses, so both refuse the same grids). ``exit_field.quadrature`` must be the shape's; a rectangle's
    weights come from each point's node on the lattice, a disc's are 1 (HF-040)."""
    shape = _get(sidecar, "exit_field", "cross_section", "shape", where=where)
    if shape not in dataset_v2.QUADRATURE_BY_SHAPE:
        raise ComparisonInputError(f"{where}: exit_field.cross_section.shape {shape!r} is not one of "
                                   f"{sorted(dataset_v2.QUADRATURE_BY_SHAPE)}")
    quadrature = _get(sidecar, "exit_field", "quadrature", where=where)
    if quadrature != dataset_v2.QUADRATURE_BY_SHAPE[shape]:
        raise ComparisonInputError(f"{where}: exit_field.quadrature {quadrature!r} is not the {shape}'s "
                                   f"{dataset_v2.QUADRATURE_BY_SHAPE[shape]!r}")
    try:
        grid = dataset_v2.declared_grid(_get(sidecar, "exit_field", "grid", where=where), f"{where} exit_field.grid")
    except DatasetV2Error as exc:
        raise ComparisonInputError(str(exc)) from exc
    return shape, grid


@dataclass
class _V3Table:
    """One 3.0 directory, checked: its sidecar's records, the key of every row, its polarization."""

    sidecar: dict
    records: dataset_v2.Records
    index: np.ndarray
    ephi: int


def _v3_table(df: pd.DataFrame, sidecar: dict | None, path: Path | None, directory: Path | None,
              where: str) -> _V3Table:
    """One 3.0 table read with its sidecar: the 3.0 column list, the sidecar's records (``dataset_v2.records``: keys
    matched to the excitation axes, t and dark per record), every row's key, the polarization, and the power pair
    (``_lit_powers``); refused here, before any T is formed. A dark record's zeros are ``_dark_contradictions``'."""
    _refuse_interim(sidecar, path or "beside the table")
    _refuse_interim_header(list(df.columns), where)
    if list(df.columns) != list(WAVEGUIDE_COLUMNS_V3):
        raise ComparisonInputError(f"{where} must carry the 3.0 columns {list(WAVEGUIDE_COLUMNS_V3)}, got "
                                   f"{list(df.columns)}")
    if sidecar is None:
        beside = f" beside {directory}" if directory is not None else ""
        raise ComparisonInputError(f"{where}: no dataset sidecar{beside}; a 3.0 table is read only with its sidecar "
                                   "(its records' t and dark flags, the declared grid)")
    records = _records(sidecar, f"the sidecar {path}" if path else "the sidecar")
    index = _row_index(df, records, where)
    ephi = _ephi_of(df, directory, where)
    _lit_powers(df, records, index, ephi, where)
    return _V3Table(sidecar, records, index, ephi)


def _checked_v3(df: pd.DataFrame, sidecar: dict | None, where: str) -> _V3Table:
    """Every check of one 3.0 table against its sidecar, in order: a 2.x sidecar or header refused naming the
    converter, every value finite (CDX-030), ``_v3_table``, then OR-038's dark rule. ``ComparisonInputError``."""
    _refuse_interim(sidecar, "beside the table")
    _refuse_interim_header(list(df.columns), where)
    problems = _non_finite(where, df)
    if problems:
        raise ComparisonInputError("; ".join(problems))
    table = _v3_table(df, sidecar, None, None, where)
    problems = _dark_contradictions(df, table.records, table.index, table.ephi, where)
    if problems:
        raise ComparisonInputError("; ".join(problems))
    return table


def check_v3_waveguide(df: pd.DataFrame, sidecar: dict | None, where: str = "the 3.0 waveguide table") -> None:
    """Raise ``ComparisonInputError`` unless a 3.0 waveguide table is consistent with its sidecar: the 3.0 column list,
    every value finite, the sidecar present and its records well formed (``dataset_v2.records``), every row at a
    declared key and every key with rows, one polarization, IngoingPower positive, every lit record's OutgoingPower
    constant within its key and equal to t * IngoingPower, and every dark record's OutgoingPower exactly 0 (OR-038,
    OR-062). A 2.x sidecar or the 16-column 2.0 header is refused naming the converter."""
    _checked_v3(df, sidecar, where)


def _relabelled(waveguide: pd.DataFrame) -> pd.DataFrame:
    view = waveguide.copy()
    view.columns = list(WAVEGUIDE_COLUMNS)
    return view


def raw_view(waveguide: pd.DataFrame, sidecar: dict, ephi: int) -> pd.DataFrame:
    """A checked 3.0 waveguide table under the 1.0 labels, for mixed-version comparisons (OR-062): every position and
    value unchanged, no factor, the six exit-field values in the stored order (HF-038), and so the 1.0 view a 1.0
    reader takes of any table. Raises ``ComparisonInputError``, before building anything, unless the table passes
    ``check_v3_waveguide`` and holds polarization ``ephi``.
    """
    return _raw_view(waveguide, sidecar, ephi, "the 3.0 waveguide table")[0]


def _raw_view(waveguide: pd.DataFrame, sidecar: dict | None, ephi: int, where: str) -> tuple[pd.DataFrame, _V3Table]:
    """``raw_view`` with the checked table's records, its diagnostics prefixed by ``where``."""
    if isinstance(ephi, bool) or ephi not in (0, 1):
        raise ComparisonInputError(f"ephi must be 0 or 1, got {ephi!r}")
    table = _checked_v3(waveguide, sidecar, where)
    if table.ephi != ephi:
        raise ComparisonInputError(f"{where} holds Ephi={table.ephi}, not {ephi}")
    return _relabelled(waveguide), table


def _keys(df: pd.DataFrame) -> set[tuple[float, float]]:
    return {(float(a), float(b)) for a, b in df[KEY_COLUMNS].drop_duplicates().itertuples(index=False, name=None)}


def _select(df: pd.DataFrame, keys: list[tuple[float, float]] | None) -> pd.DataFrame:
    """The rows at ``keys`` (within KEY_TOL_DEG), or every row when ``keys`` is None."""
    if keys is None:
        return df
    index = dataset_v2.key_index(df[KEY_COLUMNS[0]].to_numpy(float), df[KEY_COLUMNS[1]].to_numpy(float), keys)
    return df[index >= 0].reset_index(drop=True)


def _no_shared_key(name: str) -> Check:
    return Check(name, False, "fail", "no incidence key both datasets declare: nothing to compare")


def _check_columns(table: str, cand: pd.DataFrame, ref: pd.DataFrame, expected: list[str]) -> Check:
    ok = list(cand.columns) == expected and list(ref.columns) == expected
    detail = "column order matches Geant4 contract" if ok else \
        f"candidate {list(cand.columns)} / reference {list(ref.columns)} / expected {expected}"
    return Check(f"{table}.columns", ok, "fail", detail)


def _check_constant(table: str, col: str, cand: pd.DataFrame, ref: pd.DataFrame) -> Check:
    cv, rv = sorted(cand[col].astype(str).unique()), sorted(ref[col].astype(str).unique())
    ok = cv == rv and len(cv) == 1
    return Check(f"{table}.{col}", ok, "fail", f"{cv} vs {rv}", {"candidate": cv, "reference": rv})


def _check_keys(table: str, cand: pd.DataFrame, ref: pd.DataFrame) -> Check:
    ck, rk = _keys(cand), _keys(ref)
    ok = ck == rk
    detail = f"{len(ck)} incident angles" if ok else f"missing {sorted(rk - ck)} extra {sorted(ck - rk)}"
    return Check(f"{table}.keys", ok, "fail", detail, {"missing": sorted(rk - ck), "extra": sorted(ck - rk)})


def _check_ingoing(cand: pd.DataFrame, ref: pd.DataFrame, tol: Tolerances) -> Check:
    c, r = float(cand["IngoingPower"].iloc[0]), float(ref["IngoingPower"].iloc[0])
    rel = abs(c - r) / abs(r) if r else float("inf")
    return Check("waveguide.ingoing_power", rel <= tol.ingoing_rel, "fail",
                 f"{c:.9e} vs {r:.9e} (rel {rel:.2e})", {"candidate": c, "reference": r, "rel": rel})


def _transmission(df: pd.DataFrame) -> dict[tuple[float, float], float]:
    """T per key from the key's first row: OutgoingPower / IngoingPower, on both schemas (OR-062)."""
    first = df.drop_duplicates(KEY_COLUMNS)
    return {(float(a), float(b)): float(o) / float(i)
            for a, b, o, i in first[KEY_COLUMNS + ["OutgoingPower", "IngoingPower"]].itertuples(index=False, name=None)}


def _flagged(dark: Mapping[str, list[tuple[float, float]]], label: str, key: tuple[float, float]) -> bool:
    return dataset_v2.key_position(dark.get(label, []), *key) is not None


def _check_transmission(cand: pd.DataFrame, ref: pd.DataFrame, tol: Tolerances,
                        dark: Mapping[str, list[tuple[float, float]]] | None = None) -> Check:
    """T per key within ``t_atol`` or ``t_rtol``, both below ``t_noise_floor`` being noise. ``dark``, given only for a
    mixed comparison, holds the 3.0 side's dark keys (OutgoingPower exactly 0 by its flag): there the 1.0 side's T at
    or above ``t_noise_floor`` fails whatever the tolerances, since the 3.0 side says nothing is transmitted."""
    dark = dark or {}
    tc, tr = _transmission(cand), _transmission(ref)
    rows, failures, noise, contradicted = [], [], [], []
    worst_rel, worst_key = 0.0, None
    for key in sorted(set(tc) & set(tr)):
        c, r = tc[key], tr[key]
        if c < tol.t_noise_floor and r < tol.t_noise_floor:
            noise.append(key)
            rows.append({"key": list(key), "candidate": c, "reference": r, "status": "noise"})
            continue
        flagged = [label for label in ("candidate", "reference") if _flagged(dark, label, key)]
        if len(flagged) == 1:
            rows.append({"key": list(key), "candidate": c, "reference": r, "dark": flagged[0], "status": "fail"})
            failures.append(key)
            contradicted.append(key)
            continue
        rel = abs(c - r) / abs(r) if r else float("inf")
        if rel > worst_rel:
            worst_rel, worst_key = rel, key
        ok = abs(c - r) <= max(tol.t_atol, tol.t_rtol * abs(r))
        rows.append({"key": list(key), "candidate": c, "reference": r, "rel_diff": rel,
                     "status": "pass" if ok else "fail"})
        if not ok:
            failures.append(key)
    n_pass = len(rows) - len(failures) - len(noise)
    detail = f"{n_pass} pass, {len(noise)} below noise floor, {len(failures)} fail"
    if failures:
        detail += f": {failures}"
    if contradicted:
        detail += (f"; dark on the 3.0 side (OutgoingPower exactly 0) where the 1.0 side's T is at or above the noise "
                   f"floor {tol.t_noise_floor:g}: {contradicted}")
    if worst_key is not None:
        detail += f"; max rel diff {worst_rel:.3f} at {worst_key}"
    return Check("waveguide.transmission", not failures, "fail", detail,
                 {"rows": rows, "max_rel_diff": worst_rel, "max_rel_diff_key": list(worst_key) if worst_key else None})


def _magnitude(df: pd.DataFrame, pairs: list[tuple[str, str]]) -> np.ndarray:
    total = np.zeros(len(df))
    for re_col, im_col in pairs:
        total += df[re_col].to_numpy() ** 2 + df[im_col].to_numpy() ** 2
    return np.sqrt(total)


# |E| from (real, imaginary) column pairs. The 1.0 waveguide pairs are taken by label as before: |E| sums all six
# values whatever their order. A 3.0 table's pairs are its columns at the stored positions (9, 10), (11, 12), (13, 14).
WAVEGUIDE_PAIRS_V1 = [("Ex_real", "Ex_imag"), ("Ey_real", "Ey_imag"), ("Ez_real", "Ez_imag")]
FAR_FIELD_PAIRS = [("rEtheta_real", "rEtheta_imag"), ("rEphi_real", "rEphi_imag")]


def _slot_pairs(df: pd.DataFrame) -> list[tuple[str, str]]:
    names = list(df.columns)
    return [(names[i], names[i + 1]) for i in range(EXIT_FIELD_SLOTS.start, EXIT_FIELD_SLOTS.stop, 2)]


def _check_points_and_fields(table: str, cand: pd.DataFrame, ref: pd.DataFrame, coord_cols: list[str],
                             pairs: list[tuple[str, str]], coord_tol: float, tol: Tolerances) -> list[Check]:
    point_fail: list[tuple[tuple[float, float], str]] = []
    worst_coord, min_corr, max_nrmsd = 0.0, 1.0, 0.0
    compared = 0
    for key in sorted(_keys(cand) & _keys(ref)):
        mc = (cand[KEY_COLUMNS[0]] == key[0]) & (cand[KEY_COLUMNS[1]] == key[1])
        mr = (ref[KEY_COLUMNS[0]] == key[0]) & (ref[KEY_COLUMNS[1]] == key[1])
        c = cand[mc].sort_values(coord_cols).reset_index(drop=True)
        r = ref[mr].sort_values(coord_cols).reset_index(drop=True)
        if len(c) != len(r):
            point_fail.append((key, f"{len(c)} vs {len(r)} points"))
            continue
        dc = float(np.max(np.abs(c[coord_cols].to_numpy(dtype=float) - r[coord_cols].to_numpy(dtype=float))))
        worst_coord = max(worst_coord, dc)
        if dc > coord_tol:
            point_fail.append((key, f"coordinate mismatch {dc:.3e}"))
            continue
        compared += 1
        mag_c, mag_r = _magnitude(c, pairs), _magnitude(r, pairs)
        scale = float(np.max(mag_r)) or 1.0
        max_nrmsd = max(max_nrmsd, float(np.sqrt(np.mean((mag_c - mag_r) ** 2)) / scale))
        if np.std(mag_c) > 0 and np.std(mag_r) > 0:
            min_corr = min(min_corr, float(np.corrcoef(mag_c, mag_r)[0, 1]))
    points = Check(f"{table}.points", not point_fail, "fail",
                   f"grids identical (worst coordinate diff {worst_coord:.2e})" if not point_fail
                   else f"{len(point_fail)} angles differ: {point_fail[:5]}",
                   {"failures": [(list(k), d) for k, d in point_fail]})
    if compared == 0:
        fields = Check(f"{table}.fields", False, "warn", "no angles with matching grids; fields not compared",
                       {"compared_angles": 0})
    else:
        fields = Check(f"{table}.fields", min_corr >= tol.corr_warn, "warn",
                       f"{compared} angles: min |E| correlation {min_corr:.4f}, max normalized RMS diff {max_nrmsd:.4f}",
                       {"compared_angles": compared, "min_corr": min_corr, "max_nrmsd": max_nrmsd})
    return [points, fields]


def _waveguide_values(cand: pd.DataFrame, ref: pd.DataFrame, tol: Tolerances, native_v3: bool,
                      dark: Mapping[str, list[tuple[float, float]]] | None = None) -> list[Check]:
    """The waveguide checks after the gates: 1.0 (or raw-view) tables with the 1.0 labels; native 3.0 tables with the
    fields taken by position. T is OutgoingPower / IngoingPower on both (OR-062)."""
    checks = [_check_constant("waveguide", "Freq", cand, ref), _check_constant("waveguide", "Ephi", cand, ref),
              _check_keys("waveguide", cand, ref), _check_ingoing(cand, ref, tol),
              _check_transmission(cand, ref, tol, dark)]
    pairs = _slot_pairs(cand) if native_v3 else WAVEGUIDE_PAIRS_V1
    return checks + _check_points_and_fields("waveguide", cand, ref, ["X", "Y", "Z"], pairs, tol.coord_m, tol)


def _compare_waveguide(tables: dict[str, pd.DataFrame], resolved: dict[str, tuple], dirs: dict[str, Path],
                       tol: Tolerances, keys: list[tuple[float, float]] | None = None) -> list[Check]:
    """Columns, the finite gate, for 3.0 sides the sidecar records, the power pair and the dark rule, then the value
    checks: native when both sides are 3.0, through the 3.0 side's raw view when one is (mixed). Every gate reads the
    whole table; ``keys`` limits only the value checks, and an empty selection fails after the gates."""
    versions = {label: resolved[label][0] for label in tables}
    expected = {label: _COLUMNS_BY_SCHEMA[v] for label, v in versions.items()}
    cand, ref = tables["candidate"], tables["reference"]
    if versions["candidate"] == versions["reference"]:
        columns = _check_columns("waveguide", cand, ref, expected["candidate"])
    else:
        ok = all(list(tables[label].columns) == expected[label] for label in tables)
        columns = Check("waveguide.columns", ok, "fail",
                        f"candidate {versions['candidate']} and reference {versions['reference']} column lists" if ok
                        else f"candidate {list(cand.columns)} / reference {list(ref.columns)}")
    checks = [columns]
    if not columns.passed:
        return checks
    finite = _check_finite("waveguide.finite", [(f"{label} waveguide.csv", df) for label, df in tables.items()])
    checks.append(finite)
    if not finite.passed:
        return checks
    v3_sides = [label for label in tables if versions[label] == SCHEMA_3]
    v3: dict[str, _V3Table] = {}
    if v3_sides:
        problems = []
        for label in v3_sides:
            _, sidecar, path = resolved[label]
            try:
                v3[label] = _v3_table(tables[label], sidecar, path, dirs[label], f"{label} waveguide.csv")
            except ComparisonInputError as exc:
                problems.append(f"{label}: {exc}")
        checks.append(_listing("dataset.sidecar", problems,
                               "; ".join(f"{label}: {len(v3[label].records.keys)} keys, Ephi={v3[label].ephi}"
                                         for label in v3_sides) if not problems else ""))
        if problems:
            return checks
        dark = [p for label in v3_sides for p in _dark_contradictions(tables[label], v3[label].records,
                                                                       v3[label].index, v3[label].ephi,
                                                                       f"{label} waveguide.csv")]
        n_dark = sum(sum(v3[label].records.dark[v3[label].ephi]) for label in v3_sides)
        checks.append(_listing("waveguide.dark_records", dark,
                               f"{n_dark} dark record(s), each with OutgoingPower exactly 0 (OR-038)"))
        if dark:
            return checks
    if keys is not None and not keys:
        return checks + [_no_shared_key("waveguide.keys")]
    if len(v3_sides) != 1:
        return checks + _waveguide_values(_select(cand, keys), _select(ref, keys), tol, native_v3=bool(v3_sides))
    label = v3_sides[0]
    view = dict(tables)
    view[label] = _relabelled(tables[label])
    flags = {label: _dark_keys(v3[label].records, v3[label].ephi)}
    return checks + _waveguide_values(_select(view["candidate"], keys), _select(view["reference"], keys), tol,
                                      native_v3=False, dark=flags)


def _check_far_records(far: dict[str, pd.DataFrame], resolved: dict[str, tuple], dirs: dict[str, Path]) -> Check:
    """A 3.0 side's far-field table against its sidecar, over the whole table before any key selection (OR-062): one
    polarization, the directory's, and every row at a declared key with every declared key holding rows."""
    problems, found = [], []
    for label, (_, sidecar, path) in resolved.items():
        where = f"{label} far_field.csv"
        try:
            records = _records(sidecar, f"the sidecar {path}")
            ephi = _ephi_of(far[label], dirs[label], where)
            _row_index(far[label], records, where)
        except ComparisonInputError as exc:
            problems.append(f"{label}: {exc}")
            continue
        found.append(f"{label}: {len(records.keys)} keys, Ephi={ephi}")
    return _listing("far_field.records", problems, "; ".join(found))


def compare_datasets(candidate_dir: Path, reference_dir: Path, tol: Tolerances = Tolerances(),
                     keys: list[tuple[float, float]] | None = None) -> ComparisonResult:
    """Compare one dataset directory with another; either may be schema 1.0 or 3.0 (see the module docstring).

    Without ``keys`` both must hold the same incidence keys. ``keys``, the shared selection of a paired comparison
    (``pair_keys``), limits the value checks to those keys after every gate has read the whole tables; an empty
    selection fails."""
    candidate_dir, reference_dir = Path(candidate_dir), Path(reference_dir)
    dirs = {"candidate": candidate_dir, "reference": reference_dir}

    # Every file is read and every schema resolved before anything is compared: a missing or unreadable file fails a
    # check, it does not raise.
    waveguides, resolved, problems = {}, {}, []
    for label, d in dirs.items():
        try:
            waveguides[label] = _read_table(d / "waveguide.csv")
            resolved[label] = _resolve(d)
        except ComparisonInputError as exc:
            problems.append(f"{label}: {exc}")
    versions = {label: r[0] for label, r in resolved.items()}
    mixed = not problems and versions["candidate"] != versions["reference"]
    checks = [_schema_check("dataset.schema", problems, versions, mixed)]
    if problems:
        if len(waveguides) == 2:                                    # readable tables with an unknown column list
            expected = _COLUMNS_BY_SCHEMA[next(iter(versions.values()), SCHEMA_1)]
            checks.append(_check_columns("waveguide", waveguides["candidate"], waveguides["reference"], expected))
    else:
        checks += _compare_waveguide(waveguides, resolved, dirs, tol, keys)

    far, unreadable = {}, []
    for label, d in dirs.items():
        try:
            far[label] = _read_table(d / "far_field.csv")
        except ComparisonInputError as exc:
            unreadable.append(f"{label}: {exc}")
    if unreadable:
        checks.append(Check("far_field.columns", False, "fail", "; ".join(unreadable)))
        return ComparisonResult(str(candidate_dir), str(reference_dir), checks, asdict(tol), mixed_schema=mixed,
                                schemas=versions)
    cf, rf = far["candidate"], far["reference"]
    cols = _check_columns("far_field", cf, rf, FAR_FIELD_COLUMNS)
    checks.append(cols)
    if cols.passed:
        finite = _check_finite("far_field.finite", [("candidate far_field.csv", cf), ("reference far_field.csv", rf)])
        checks.append(finite)
        v3_sides = [label for label in far if versions.get(label) == SCHEMA_3]
        if finite.passed and v3_sides:
            records = _check_far_records(far, {label: resolved[label] for label in v3_sides}, dirs)
            checks.append(records)
            finite = records
        if finite.passed and keys is not None and not keys:
            checks.append(_no_shared_key("far_field.keys"))
        elif finite.passed:
            cf, rf = _select(cf, keys), _select(rf, keys)
            checks += [_check_constant("far_field", "Freq", cf, rf), _check_constant("far_field", "Ephi", cf, rf),
                       _check_keys("far_field", cf, rf)]
            checks += _check_points_and_fields("far_field", cf, rf, ["Theta", "Phi"], FAR_FIELD_PAIRS, tol.angle_deg,
                                               tol)

    return ComparisonResult(str(candidate_dir), str(reference_dir), checks, asdict(tol), mixed_schema=mixed,
                            schemas=versions)


EXIT_VALUES = ["Ex_real", "Ey_real", "Ez_real", "Ex_imag", "Ey_imag", "Ez_imag"]
FAR_VALUES = ["rEtheta_real", "rEtheta_imag", "rEphi_real", "rEphi_imag"]


def _overlap(a: np.ndarray, b: np.ndarray, weight: np.ndarray | None = None) -> float | None:
    """Re of sum(a . conj b) / sqrt(sum|a|^2 sum|b|^2) from stored real/imaginary parts.

    Equal to the sum of products of the stored reals however they pair into complex components, so the
    exit-field column order (HF-038) does not change it."""
    w = np.ones(len(a)) if weight is None else weight
    p0, p1 = float(np.sum(w[:, None] * a * a)), float(np.sum(w[:, None] * b * b))
    if p0 <= 0.0 or p1 <= 0.0:
        return None
    return float(np.sum(w[:, None] * a * b) / np.sqrt(p0 * p1))


def _paired_keys(tables, tol: Tolerances):
    """Per key common to the two polarizations, its (exit, exit, far, far) rows, and the problems: keys present in
    one polarization only, and keys whose rows do not pair by order, as BBRsim pairs them."""
    (w0, f0), (w1, f1) = tables
    paired, problems = {}, []
    keys0, keys1 = _keys(w0), _keys(w1)
    if keys0 != keys1:
        problems.append(f"incidence keys differ between the polarizations: {sorted(keys0 ^ keys1)}")
    for key in sorted(keys0 & keys1):
        def sel(df):
            return df[(df[KEY_COLUMNS[0]] == key[0]) & (df[KEY_COLUMNS[1]] == key[1])].reset_index(drop=True)
        a, b, fa, fb = sel(w0), sel(w1), sel(f0), sel(f1)
        if len(a) != len(b) or not np.allclose(a[["X", "Y", "Z"]].to_numpy(float), b[["X", "Y", "Z"]].to_numpy(float),
                                               rtol=0.0, atol=tol.coord_m):
            problems.append(f"{key}: exit points do not pair by row")
            continue
        if len(fa) != len(fb) or not np.allclose(fa[["Theta", "Phi"]].to_numpy(float), fb[["Theta", "Phi"]].to_numpy(float),
                                                 rtol=0.0, atol=tol.angle_deg):
            problems.append(f"{key}: far-field grids do not pair by row")
            continue
        paired[key] = (a, b, fa, fb)
    return paired, problems


def _state(t: list[float], tol: Tolerances) -> str:
    return ("dark" if max(t) < tol.t_noise_floor or min(t) < tol.pair_dark_ratio * max(t)
            else "lit" if min(t) > tol.pair_lit_ratio * max(t) else "between")


def _pair_stats(tables, tol: Tolerances, flags: list[_V3Table] | None = None):
    """Per key of one 1.0 (Ephi=0, Ephi=1) pair, or a 3.0 pair's raw views: T0, T1, exit and far-field Re rho, and
    whether the key is dark. With ``flags`` (a 3.0 side's checked tables, in a mixed comparison) a key either
    polarization's record flags dark is dark, and ``dark`` holds the two flags.

    Rows pair by order within a key, as BBRsim pairs them; a pairing BBRsim would refuse is a problem."""
    paired, problems = _paired_keys(tables, tol)
    stats = {}
    for key, (a, b, fa, fb) in paired.items():
        t = [float(df["OutgoingPower"].iloc[0]) / float(df["IngoingPower"].iloc[0]) for df in (a, b)]
        sin_t = np.sin(np.radians(fa["Theta"].to_numpy(float)))
        stats[key] = {
            "T0": t[0], "T1": t[1],
            "state": _state(t, tol),
            "rho_exit": _overlap(a[EXIT_VALUES].to_numpy(float), b[EXIT_VALUES].to_numpy(float)),
            "rho_far": _overlap(fa[FAR_VALUES].to_numpy(float), fb[FAR_VALUES].to_numpy(float), sin_t),
        }
        if flags is not None:
            dark = tuple(_record_dark(table, key) for table in flags)
            stats[key]["dark"] = dark
            if any(dark):
                stats[key]["state"] = "dark"
    return stats, problems


def _record_dark(table: _V3Table, key: tuple[float, float]) -> bool:
    k = dataset_v2.key_position(table.records.keys, *key)
    return bool(k is not None and table.records.dark[table.ephi][k])


def _pair_stats_v3(tables, v3: list[_V3Table], lattice: tuple[str, ExitGrid | None], tol: Tolerances):
    """Per key of one native 3.0 pair (HF-042, OR-062): T_p = OutgoingPower / IngoingPower; exit Re rho on E_t = (Ex,
    Ey), read by position, with the dimensionless quadrature weights of the declared lattice (trapezoid by each
    point's node for a rectangle, 1 for a disc); dark masking: a key where either basis is dark has rho 0 for the exit
    and the far field, its stored fields unread, and is not judged for rho."""
    paired, problems = _paired_keys(tables, tol)
    shape, grid = lattice
    stats = {}
    for key, (a, b, fa, fb) in paired.items():
        t = [float(df["OutgoingPower"].iloc[0]) / float(df["IngoingPower"].iloc[0]) for df in (a, b)]
        dark = [_record_dark(table, key) for table in v3]
        masked = any(dark)
        try:
            weights = (dataset_v2.node_weights(a["Y"].to_numpy(float), a["Z"].to_numpy(float), grid)
                       if shape == "rectangle" else np.ones(len(a)))
            rho_exit = dataset_v2.rho(a.iloc[:, EXIT_FIELD_SLOTS].to_numpy(float),
                                      b.iloc[:, EXIT_FIELD_SLOTS].to_numpy(float), weights, dark[0], dark[1])
        except dataset_v2.DatasetV2Error as exc:
            problems.append(f"{key}: {exc}")
            continue
        sin_t = np.sin(np.radians(fa["Theta"].to_numpy(float)))
        stats[key] = {
            "T0": t[0], "T1": t[1],
            "state": "dark" if masked else _state(t, tol),
            "rho_exit": rho_exit,
            "rho_far": (0.0 if masked
                        else _overlap(fa[FAR_VALUES].to_numpy(float), fb[FAR_VALUES].to_numpy(float), sin_t)),
            "masked": masked,
        }
    return stats, problems


def _check_pair_ephi(candidate, reference) -> Check:
    wrong = []
    for label, tables in (("candidate", candidate), ("reference", reference)):
        for expected, (wg, ff) in enumerate(tables):
            found = sorted({int(v) for v in wg["Ephi"].unique()} | {int(v) for v in ff["Ephi"].unique()})
            if found != [expected]:
                wrong.append(f"{label} directory {expected + 1} holds Ephi {found}, expected [{expected}]")
    return Check("pair.ephi", not wrong, "fail", "Ephi=0 then Ephi=1 on both sides" if not wrong else "; ".join(wrong))


def _check_rho(name: str, field: str, cs: dict, rs: dict, tol: Tolerances) -> Check:
    rows, failures, dark = [], [], 0
    for key in sorted(set(cs) & set(rs)):
        c, r = cs[key], rs[key]
        if {c["state"], r["state"]} == {"dark", "lit"}:
            # A polarization cut off on one side and lit on the other is a difference, not a key to skip.
            rows.append({"key": list(key), "candidate_state": c["state"], "reference_state": r["state"], "status": "fail"})
            failures.append(key)
            continue
        if c["state"] != "lit" or r["state"] != "lit" or c[field] is None or r[field] is None:
            dark += 1
            continue
        ok = abs(c[field] - r[field]) <= tol.rho_atol
        rows.append({"key": list(key), "candidate": c[field], "reference": r[field], "status": "pass" if ok else "fail"})
        if not ok:
            failures.append(key)
    detail = f"{len(rows) - len(failures)} pass, {dark} dark or near-dark (not judged), {len(failures)} fail"
    if failures:
        detail += f": {failures}"
    values = {"rows": rows}
    masked = [list(k) for k in sorted(set(cs) | set(rs)) if cs.get(k, {}).get("masked") or rs.get(k, {}).get("masked")]
    if masked:
        detail += f"; {len(masked)} with a dark basis (rho = 0, masked)"
        values["masked"] = masked
    return Check(name, not failures, "fail", detail, values)


def _check_mixed(cs: dict, rs: dict, tol: Tolerances) -> Check:
    """The equal-plus and equal-minus transmissions per key. In a mixed comparison a 3.0 side's dark record (its
    ``dark`` flags; OutgoingPower exactly 0) against a 1.0 T at or above ``t_noise_floor`` fails, whatever the
    tolerances (OR-062)."""
    rows, failures = [], []
    for key in sorted(set(cs) & set(rs)):
        pred = {}
        for label, s in (("candidate", cs[key]), ("reference", rs[key])):
            cross = np.sqrt(s["T0"] * s["T1"]) * (s["rho_exit"] or 0.0)
            pred[label] = (0.5 * (s["T0"] + s["T1"]) + cross, 0.5 * (s["T0"] + s["T1"]) - cross)
        for sign, i in (("plus", 0), ("minus", 1)):
            c, r = pred["candidate"][i], pred["reference"][i]
            if c < tol.t_noise_floor and r < tol.t_noise_floor:
                continue
            ok = abs(c - r) <= max(tol.t_atol, tol.t_rtol * abs(r))
            rows.append({"key": list(key), "state": sign, "candidate": c, "reference": r, "status": "pass" if ok else "fail"})
            if not ok:
                failures.append((key, sign))
        for flagged, other in ((cs[key], rs[key]), (rs[key], cs[key])):
            if "dark" not in flagged or "dark" in other:
                continue
            for e in (0, 1):
                if flagged["dark"][e] and other[f"T{e}"] >= tol.t_noise_floor:
                    rows.append({"key": list(key), "state": f"Ephi={e} dark", "candidate": cs[key][f"T{e}"],
                                 "reference": rs[key][f"T{e}"], "status": "fail"})
                    failures.append((key, f"Ephi={e} dark"))
    detail = f"{len(rows) - len(failures)} pass, {len(failures)} fail"
    if failures:
        detail += f": {failures}"
    return Check("pair.mixed_transmission", not failures, "fail", detail, {"rows": rows})


def pair_keys(candidate: tuple[Path, Path], reference: tuple[Path, Path]) -> list[tuple[float, float]] | None:
    """The shared-key selection of a paired comparison (CDX-026, S42): the keys both sides' sidecars declare
    (``excitation`` phi x theta), in the candidate's order, when every directory of both sides has its sidecar; None
    when a side declares no grid, and then the two sides must hold the same keys. A declared key outside the
    intersection is not compared, but still validated by each comparison's gates."""
    from bbsim import field_pairing                     # here, not at the top: field_pairing imports this module

    declared = []
    for dirs in (candidate, reference):
        paths = {sidecar_path(Path(d)) for d in dirs}
        if None in paths or len(paths) != 1:
            return None
        path = paths.pop()
        try:
            declared.append(field_pairing.declared_keys(_read_sidecar(path), f"the sidecar {path}"))
        except (ComparisonInputError, field_pairing.PairingRefused):
            return None                                  # the comparisons' own gates refuse the sidecar
    return [k for k in declared[0] if dataset_v2.key_position(declared[1], *k) is not None]


def _pointwise(sides: Mapping[str, tuple[Path, Path]], keys: list[tuple[float, float]] | None) -> list[Check]:
    """The pointwise rows ``pair.pointwise.inputs`` and ``pair.pointwise`` (``bbsim.field_pairing``)."""
    from bbsim import acceptance_gate, field_pairing    # here, not at the top: field_pairing imports this module

    inputs = acceptance_gate.InputCapture()
    try:
        cand = field_pairing.read_side("candidate", sides["candidate"], inputs, keys)
        ref = field_pairing.read_side("reference", sides["reference"], inputs, keys)
        shared = keys if keys is not None else field_pairing.shared_keys(cand, ref)
        result = field_pairing.compare_sides(cand, ref, shared)
    except field_pairing.PairingRefused as exc:
        result = field_pairing.PairingResult({}, {}, [], [str(exc)], field_pairing._coverage(keys or [], []), {})
    return field_pairing.checks("pair", result)


def compare_polarization_pair(candidate: tuple[Path, Path], reference: tuple[Path, Path],
                              tol: Tolerances = Tolerances()) -> ComparisonResult:
    """Compare what coherent transport uses and the per-directory comparison cannot see (CDX-005).

    Each argument is (Ephi=0 directory, Ephi=1 directory). The checks are: the exit-field and far-field
    overlap Re rho of the two polarizations (BBRsim's polarization cross term; the far field weighted by
    sin(Theta)), and the transmission of equal-amplitude mixed states, T = (T0+T1)/2 +- sqrt(T0 T1) Re rho. A
    relative sign or phase change between the polarizations fails them where Re rho is away from 0; a phase common
    to both does not. Keys where one polarization is cut off are skipped for rho. Where rho is near 0 (normal
    incidence, E along one axis) the equal-plus and equal-minus transmissions are equal, so these rows cannot see a
    relative sign there, although it still moves BBRsim's exit points and directions; the pointwise rows below
    compare those. T is the producer's OutgoingPower / IngoingPower, not BBRsim's load-time value divided by the key's
    top eigenvalue above 1.

    Both directories of a side share one schema. Two 3.0 sides are compared natively (HF-042, OR-062): T is
    OutgoingPower / IngoingPower; exit rho is taken on E_t with the quadrature weights of the sidecar's declared
    lattice; a key with a dark basis on either polarization has rho 0 (dark masking) and is not judged for rho. A 3.0
    side against a 1.0 side is compared through the 3.0 side's raw views (the 1.0 labels, every value in place), the
    3.0 side's dark records count as dark, and one against a 1.0 T at or above ``t_noise_floor`` fails the mixed
    transmission; the result is marked ``mixed_schema``. Before anything is compared every numeric value must be finite
    (CDX-030), and every 3.0 table must agree with its sidecar's records: the power pair of every lit record and
    OutgoingPower exactly 0 on every dark one (OR-038).

    Integrated quantities cannot see a relative sign at a key whose overlap integrates to zero, where it still swaps
    BBRsim's equal-plus and equal-minus draws (CDX-026). So two more rows compare the common-normalized densities g0, g1
    and h point by point (``bbsim.field_pairing``, S42): ``pair.pointwise.inputs`` refuses misaligned or invalid
    inputs, and ``pair.pointwise`` reports the deviations, judged only when the module's policy is enforce.

    Keys: when every directory has a sidecar, the keys compared are those both sides declare (``pair_keys``), each
    side's tables validated over all of its own; a 35-key solve then pairs with a 15-key one on the nine they share,
    and an empty intersection fails. Without sidecars the two sides must hold the same keys.
    """
    sides = {"candidate": tuple(Path(d) for d in candidate), "reference": tuple(Path(d) for d in reference)}
    names = (f"{candidate[0]} + {candidate[1]}", f"{reference[0]} + {reference[1]}")
    resolved: dict[str, list[tuple]] = {}
    versions: dict[str, str] = {}
    problems: list[str] = []
    tables: dict[str, list[tuple[pd.DataFrame, pd.DataFrame]]] = {}
    for label, dirs in sides.items():
        found, read = [], []
        for i, d in enumerate(dirs):
            try:
                read.append((_read_table(d / "waveguide.csv"), _read_table(d / "far_field.csv")))
                found.append(_resolve(d))
            except ComparisonInputError as exc:
                problems.append(f"{label} directory {i + 1}: {exc}")
        tables[label] = read
        if len(found) == 2 and found[0][0] != found[1][0]:
            problems.append(f"{label}: directory 1 is schema {found[0][0]} and directory 2 schema {found[1][0]}; the "
                            "two polarizations of one dataset share one schema")
        elif len(found) == 2:
            resolved[label], versions[label] = found, found[0][0]
    mixed = not problems and versions["candidate"] != versions["reference"]
    checks = [_schema_check("pair.schema", problems, versions, mixed)]

    def result() -> ComparisonResult:
        return ComparisonResult(names[0], names[1], checks, asdict(tol), mixed_schema=mixed, schemas=versions)

    if problems:
        return result()
    finite = _check_finite("pair.finite", [(f"{label} directory {i + 1} {name}", df)
                                           for label, pair in tables.items() for i, (wg, ff) in enumerate(pair)
                                           for name, df in (("waveguide.csv", wg), ("far_field.csv", ff))])
    checks.append(finite)
    if not finite.passed:
        return result()

    # 3.0 sides: the sidecar's records, the power pair and the lattice, then the dark rule, before any relabelled view
    # or masking (OR-038, OR-062).
    v3_sides = [label for label in sides if versions[label] == SCHEMA_3]
    v3: dict[str, list[_V3Table]] = {}
    lattice: dict[str, tuple[str, ExitGrid | None]] = {}
    problems = []
    for label in v3_sides:
        (_, sidecar0, path0), (_, sidecar1, path1) = resolved[label]
        try:
            if sidecar0 != sidecar1:
                raise ComparisonInputError(f"the two directories' sidecars differ ({path0}, {path1}): not one dataset")
            v3[label] = [_v3_table(tables[label][i][0], sidecar0, path0, sides[label][i],
                                   f"{label} directory {i + 1} waveguide.csv") for i in (0, 1)]
            lattice[label] = _declared_lattice(sidecar0, f"the sidecar {path0}")
        except ComparisonInputError as exc:
            problems.append(f"{label}: {exc}")
    if v3_sides:
        checks.append(_listing("pair.sidecar", problems, "; ".join(
            f"{label}: {len(v3[label][0].records.keys)} keys, {lattice[label][0]} lattice" for label in v3_sides)
            if not problems else ""))
        if problems:
            return result()
        dark = [p for label in v3_sides for i, table in enumerate(v3[label])
                for p in _dark_contradictions(tables[label][i][0], table.records, table.index, table.ephi,
                                              f"{label} directory {i + 1} waveguide.csv")]
        checks.append(_listing("pair.dark_records", dark,
                               "every dark record carries OutgoingPower exactly 0 (OR-038)"))
        if dark:
            return result()

    if mixed:
        label = v3_sides[0]
        tables[label] = [(_relabelled(wg), ff) for wg, ff in tables[label]]
    cand, ref = tables["candidate"], tables["reference"]
    checks.append(_check_pair_ephi(cand, ref))
    if v3_sides and not mixed:
        (cs, cp), (rs, rp) = (_pair_stats_v3(tables[label], v3[label], lattice[label], tol) for label in sides)
    else:
        (cs, cp), (rs, rp) = (_pair_stats(tables[label], tol, v3.get(label)) for label in sides)
    problems = [f"candidate {p}" for p in cp] + [f"reference {p}" for p in rp]
    selection = pair_keys(sides["candidate"], sides["reference"])
    ok_detail = "both pairs pair by row at every key"
    if selection is None:
        for (cw, _), (rw, _), e in zip(cand, ref, (0, 1)):
            if _keys(cw) != _keys(rw):
                problems.append(f"Ephi={e} incidence keys differ from the reference: missing "
                                f"{sorted(_keys(rw) - _keys(cw))} extra {sorted(_keys(cw) - _keys(rw))}")
    else:
        if not selection:
            problems.append("no incidence key both datasets declare: nothing to compare")
        for label, stats in (("candidate", cs), ("reference", rs)):
            missing = [k for k in selection if dataset_v2.key_position(list(stats), *k) is None]
            if missing:
                problems.append(f"the {label} lacks the shared key {key_text(missing[0])} ({len(missing)} missing)")
        ok_detail += (f"; {len(selection)} shared keys compared (candidate declares {len(_keys(cand[0][0]))}, "
                      f"reference {len(_keys(ref[0][0]))})")

        def chosen(stats: dict) -> dict:
            return {k: v for k, v in stats.items() if dataset_v2.key_position(selection, *k) is not None}

        cs, rs = chosen(cs), chosen(rs)
    checks.append(Check("pair.points", not problems, "fail", ok_detail if not problems else "; ".join(problems[:5])))
    checks += [_check_rho("pair.exit_overlap", "rho_exit", cs, rs, tol),
               _check_rho("pair.far_field_overlap", "rho_far", cs, rs, tol),
               _check_mixed(cs, rs, tol)]
    checks += _pointwise(sides, selection)
    return result()
