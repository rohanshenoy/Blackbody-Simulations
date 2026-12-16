"""Acceptance of a schema-3.0 re-export against its schema-1.0 or 3.0 source (HF-050, HF-052; CDX-026; OR-062).

Usage::

    python -m bbsim.reexport_check --source JOB --fresh JOB [--poynting JSON]
    python -m bbsim.reexport_check --preflight --source JOB --poynting JSON

``--source`` is a finished schema-1.0 or 3.0 job; ``--fresh`` is the 3.0 job ``run_frequency --from-solved`` made from
it on a copy of its solved project (HF-050). On the HPC this is the gate before re-exported trees are assembled. Run it
from the checkout that made the re-export: the embedded column-order reference is checked against this checkout's
exporter files, as the runner checks it.

``--preflight`` runs before the re-export, so that the cluster's ``reexport.sbatch`` refuses
before any AEDT session starts:
the --poynting record must exist, be made on this source (its ``manifest_sha256``) and hold every key of the source
manifest's excitation lists for both polarizations, each with a finite ``exit.flux_z_w``. It reads step 8b's record
with the same parser as the ``powers.poynting`` row below (``read_poynting``). It prints ``PREFLIGHT: PASS`` and
exits 0, or lists the problems, prints ``PREFLIGHT: FAIL <n>`` and exits 2.

Only a declared schema-1.0 or 3.0 source and a declared schema-3.0 fresh job are compared, and neither may carry a
conversion mark (``provenance.converted_from``): a dataset converted from 2.0 is no job the runner wrote. The versions
come from each job's ``*.dataset.json`` sidecar, never from a config without ``output.schema``. The marks are read
before any root manifest; a side declaring the interim 2.x is refused, naming the converter; any other pair, a missing
sidecar or a declaration that a manifest or a CSV header contradicts fails before any value is read. Then, in order:

1. Identity: dataset, frequency, keys, lattice and cross-section; the fresh sidecar's re-export record names this
   source's manifest; every value finite; every exit point (X, Y, Z) equal to 1e-12 m in the same order, and the
   far-field angles likewise.
2. Column order (HF-041, HF-052): the fresh job's embedded reference is validated as the runner validates it; for
   the crack1 500 GHz reference job its kept raw tables are re-evaluated and the source's raw fields are judged by
   the same rule. Other jobs are not held to an Ex-dominance rule; step 3 compares their slots by position.
3. Exit field (CDX-026), per key and polarization, by position, both sides as exported (OR-062): every value within
   eps of max |source| over the six slots, with no factor. A source whose six values are all zero needs a record dark
   by the fresh |Re S| (<= 1e-12 A I, OR-038) whose values are exactly zero.
4. Far field, not rescaled: within eps of the source; a zero source key exactly zero.
5. Rim (HF-029, discs only): the source's zero-filled points come back exactly zero and the zero-fill counts match;
   a zero-source record that the fresh sidecar declares dark, all of whose rows are zero, is exempt from the count and
   still comes back exactly zero.
6. Powers (OR-062, OR-038): the fresh manifest's raw powers (signed flux and |Re S|) complete and finite, the fresh
   sidecar's flux equal to them, and for a 3.0 source its manifest's raw powers likewise; the sidecar's dark flags
   equal to |Re S| <= 1e-12 A I; stored OutgoingPower exactly 0 on every row of a record dark by |Re S| and equal to
   |Re S| otherwise; the sidecar's t equal to OutgoingPower / IngoingPower (``compare.key_power_problems``);
   IngoingPower = A I; the fresh |Re S| equal to the source's OutgoingPower (1.0 source) or its manifest's |Re S|
   (3.0 source, dark keys included) to 1e-4; with ``--poynting`` (step 8b's poynting.json, written by
   ``diagnose_poynting.py``, archived with the cluster scripts), the raw flux equal to step 8b's ``flux_z_w`` to
   1e-4. Both comparisons take an absolute 1e-12 A I at zero (CDX-009).
7. Convergence (CDX-025): the source's saved tables re-qualified at its recorded target; both polarizations must
   qualify and agree field by field with the fresh qualification, and with the source manifest's record if it has one.
8. Binding (CDX-038): every file the rows read was read through one ``acceptance_gate.InputCapture``, which hashed
   the very bytes each reader parsed (the raw tables' and convergence tables' hashes are those of the bytes judged);
   at the end every evidence file (``acceptance_gate.evidence_files``: both jobs' core files and convergence tables,
   the kept raw tables when the method is ``reference``, the --poynting record) is hashed again. A file that changed,
   or required evidence that is missing, fails the row. The report's ``binding`` holds those digests, which assembly
   checks against the files before copying them.

The rows are ``ROW_ORDER``; ``required_rows()`` names those every passing report holds at fail severity (the raw
column-order tables, the rim and the --poynting comparison are info when they do not apply). Missing, malformed or
non-finite input fails the row that needs it; nothing is compared with NaN. Every row, the largest deviations, the
binding and the verdict go to ``<fresh>/reexport_check.json``, written after the table is printed and only into a
fresh job whose sidecar declares schema 3.x and carries no conversion mark, so a swapped --source/--fresh never writes
into a schema-1 source and nothing is written into a converted dataset; a report that cannot be written is named on its
own ``report:`` line and fails the run, without a traceback. The printed table ends in ``REEXPORT: PASS`` or
``REEXPORT: FAIL <n>`` (n failing rows, the report counted). Exit code 0 on PASS, 1 on FAIL, 2 when a job directory or
the --poynting file is missing.
"""
from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bbsim import acceptance_gate, compare, dataset_v2, schema
from bbsim.acceptance_rows import RowVerdicts, guard
from bbsim.acceptance_rows import Refused as _Refused
from bbsim.acceptance_rows import at_key as _where
from bbsim.acceptance_rows import get as _get
from bbsim.acceptance_rows import match_records as _match_records
from bbsim.acceptance_rows import number as _number
from bbsim.acceptance_rows import phi_theta as _phi_theta
from bbsim.acceptance_rows import read_json as _read_json
from bbsim.acceptance_rows import relative as _relative
from bbsim.acceptance_rows import row as _row
from bbsim.acceptance_rows import strict_records as _strict
from bbsim.compare import Check
from bbsim.convergence import qualify
from bbsim.dataset_v2 import CONVERT_COMMAND, key_text
from bbsim.extract import ExitGrid
from bbsim.manifest import REPO_ROOT, sha256_file, write_json
from bbsim.naming import dataset_dir_name

REPORT_NAME = "reexport_check.json"
SOURCE_SCHEMAS = ("1.0", "3.0")
FRESH_SCHEMA = "3.0"
FRESH_MAJOR = "3"          # the report goes only into an unconverted fresh job whose sidecar declares this major
INTERIM_MAJOR = "2"        # read by no checker: converted to 3.0 first (OR-062)
SUPPORTED = (f"a schema {' or '.join(repr(v) for v in SOURCE_SCHEMAS)} source re-exported as schema "
             f"{FRESH_SCHEMA!r}, neither converted from 2.0")
# Per declared version: the integer config.py records in config.output.schema, and the waveguide.csv header.
DECLARES = {"1.0": (1, tuple(schema.WAVEGUIDE_COLUMNS)), "3.0": (3, dataset_v2.WAVEGUIDE_COLUMNS_V3)}

EPS = 1e-6                 # field match: |fresh - source| <= EPS * max |source| (CDX-026)
ABS_RE_S_REL = 1e-4        # fresh |Re S| against the source's, as step 8b compared them
POYNTING_REL = 1e-4        # fresh raw flux against step 8b's flux_z_w
STORED_REL = 1e-12         # a stored OutgoingPower, IngoingPower or flux against the value it records
COORD_M = 1e-12            # exit points, source against fresh: BBRsim pairs rows to this
KEY_DEG = dataset_v2.KEY_TOL_DEG
DARK_REL = dataset_v2.DARK_REL

ROW_ORDER = ["schema.declared", "identity.dataset", "identity.finite", "identity.points", "column_order.reference",
             "column_order.raw_tables", "exit_field.dark", "exit_field.values", "far_field.values", "rim.zero_fill",
             "powers.raw_records", "powers.dark", "powers.outgoing", "powers.t", "powers.ingoing", "powers.abs_re_s",
             "powers.poynting", "convergence", "binding.inputs"]
# Rows that are info when they do not apply: the raw tables off the reference job, the rim off a disc, --poynting
# not given.
CONDITIONAL_ROWS = ("column_order.raw_tables", "rim.zero_fill", "powers.poynting")

_WG = {name: i for i, name in enumerate(dataset_v2.WAVEGUIDE_COLUMNS_V3)}   # positions 0-8 are the same in 1.0
_FF = {name: i for i, name in enumerate(schema.FAR_FIELD_COLUMNS)}
FIELDS = schema.EXIT_FIELD_SLOTS                                        # the six stored exit-field slots
FAR_VALUES = slice(_FF["rEphi_real"], _FF["rEtheta_imag"] + 1)          # the four far-field values
OUTGOING, INGOING = _WG["OutgoingPower"], _WG["IngoingPower"]
XYZ = slice(_WG["X"], _WG["Z"] + 1)
QUALIFICATION_FIELDS = ("achieved", "target", "passes_completed", "max_passes", "converged", "qualified", "reasons")
EXIT_ROWS = ("exit_field.dark", "exit_field.values")

_MISSING = object()


def tolerances(eps: float = EPS) -> dict[str, float]:
    """The tolerances a report records, and assembly expects (``acceptance_gate.expected_tolerances``)."""
    return {"eps": eps, "abs_re_s_rel": ABS_RE_S_REL, "poynting_rel": POYNTING_REL, "stored_rel": STORED_REL,
            "coord_m": COORD_M, "key_deg": KEY_DEG, "dark_rel": DARK_REL}


def required_rows() -> dict[str, str]:
    """The rows every passing 3.0 re-export report holds, by name, at their severity (fail): ``ROW_ORDER`` but the
    conditional rows, which are info when they do not apply (``acceptance_gate.expected_rows``)."""
    return {name: "fail" for name in ROW_ORDER if name not in CONDITIONAL_ROWS}


# --- small helpers ---------------------------------------------------------------------------------------------------

def _major(version: object) -> str | None:
    return version.split(".")[0] if isinstance(version, str) else None


def _conversion_mark(sidecar: Mapping) -> str | None:
    """Why ``sidecar`` carries a conversion mark (``provenance.converted_from``, or a provenance that cannot be read
    for one), or None when it carries none."""
    try:
        mark = dataset_v2.converted_from(sidecar)
    except dataset_v2.DatasetV2Error as exc:
        return f"has a conversion mark that cannot be read ({exc})"
    if mark is None:
        return None
    return f"carries provenance.converted_from (converted from schema_version {mark.get('schema_version')!r})"


def _integer(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise _Refused(f"{where} must be an integer, got {value!r}")
    return int(value)


def _same_value(a: object, b: object, rel: float = 1e-12) -> bool:
    numeric = (int, float, np.integer, np.floating)
    if isinstance(a, numeric) and isinstance(b, numeric) and not isinstance(a, bool) and not isinstance(b, bool):
        return math.isfinite(float(a)) and math.isfinite(float(b)) and math.isclose(float(a), float(b), rel_tol=rel)
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return set(a) == set(b) and all(_same_value(a[k], b[k], rel) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same_value(x, y, rel) for x, y in zip(a, b))
    return a == b


def _rim_key(record: object, where: str) -> tuple[float, float]:
    key = record.get("key") if isinstance(record, Mapping) else None
    if not isinstance(key, (list, tuple)) or len(key) != 2:
        raise _Refused(f"{where}.key must be [phi, theta], got {key!r}")
    return _number(key[0], f"{where}.key[0]"), _number(key[1], f"{where}.key[1]")


# --- the result ------------------------------------------------------------------------------------------------------

@dataclass
class ReexportResult(RowVerdicts):
    """The rows in order, the largest deviation of each compared quantity (value, limit, where), the tolerances
    used, where the JSON report goes and whether it was written, and the verdict. A report that could not be written
    fails the run."""

    source: str
    fresh: str
    poynting: str | None
    checks: list[Check]
    largest_deviation: dict[str, dict[str, Any]]
    tolerances: dict[str, float]
    report_target: str | None = None   # <fresh>/reexport_check.json for a declared, unconverted 3.x job, else None
    report: str | None = None          # the JSON written (``write_report``)
    report_error: str | None = None    # why it could not be written
    binding: dict | None = None        # acceptance_gate.binding_block over the bytes the rows read (CDX-038)

    @property
    def passed(self) -> bool:
        return super().passed and self.report_error is None

    @property
    def verdict(self) -> str:
        if self.passed:
            return "REEXPORT: PASS"
        return f"REEXPORT: FAIL {len(self.failures) + (1 if self.report_error else 0)}"

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "fresh": self.fresh, "poynting": self.poynting, "passed": self.passed,
                "failed": len(self.failures), "verdict": self.verdict, "tolerances": dict(self.tolerances),
                "checks": [asdict(c) for c in self.checks],
                "largest_deviations": {k: dict(v) for k, v in self.largest_deviation.items()}, "binding": self.binding}

    def format_table(self) -> str:
        return self.format_rows() + "\n" + self.format_footer()

    def format_footer(self) -> str:
        """The report line and the verdict: what ``main`` prints after writing the report."""
        if self.report:
            report = f"report: {self.report}"
        elif self.report_error:
            report = f"report: {self.report_error}"
        else:
            report = ("report: not written (the fresh job's sidecar does not declare schema 3.x, or carries a "
                      "conversion mark; a schema-1 source or a converted dataset is never written)")
        return "\n".join(["", report, "", self.verdict])

    def format_rows(self) -> str:
        """The header, the rows and the largest deviations: what ``main`` prints before writing the report."""
        lines = [f"source:   {self.source}", f"fresh:    {self.fresh}"]
        if self.poynting:
            lines.append(f"poynting: {self.poynting}")
        lines += ["tolerances: " + " ".join(f"{k}={v:g}" for k, v in self.tolerances.items()), ""]
        for c in self.checks:
            status = ("PASS" if c.passed else "FAIL") if c.severity == "fail" else ("INFO" if c.passed else "SKIP")
            lines.append(f"{status:4} {c.name:25} {c.detail}")
        if self.largest_deviation:
            lines += ["", "largest deviations:"]
            for name, d in self.largest_deviation.items():
                lines.append(f"  {name:16} {d['value']:.3g} (limit {d['limit']:.3g}) at {d['where']}")
        return "\n".join(lines)


# --- the acceptance --------------------------------------------------------------------------------------------------

@dataclass
class _Job:
    label: str
    root: Path
    sidecar: dict = field(default_factory=dict)
    manifest: dict = field(default_factory=dict)
    # Per Ephi, every CSV column as float by its position; column 0 (the Freq label) is NaN, its labels kept apart.
    waveguide: dict[int, np.ndarray] = field(default_factory=dict)
    far_field: dict[int, np.ndarray] = field(default_factory=dict)
    freq_labels: dict[tuple[str, int], set[str]] = field(default_factory=dict)

    def csv(self, ephi: int, name: str) -> Path:
        dataset_id = _get(self.sidecar, "dataset_id", where=f"the {self.label} sidecar")
        frequency = _number(_get(self.sidecar, "frequency_ghz", where=f"the {self.label} sidecar"),
                            f"the {self.label} sidecar's frequency_ghz")
        if not isinstance(dataset_id, str) or not dataset_id:
            raise _Refused(f"the {self.label} sidecar's dataset_id must be a non-empty string, got {dataset_id!r}")
        return self.root / dataset_dir_name(dataset_id, frequency, ephi) / name


class _Acceptance:
    def __init__(self, source: Path, fresh: Path, poynting: Path | None, eps: float):
        self.source, self.fresh = _Job("source", source), _Job("fresh", fresh)
        self.poynting, self.eps = poynting, eps
        self.largest: dict[str, dict[str, Any]] = {}
        self.keys: list[tuple[float, float]] | None = None
        self.theta_list: list[float] = []
        self.grid: ExitGrid | None = None
        self.h_m: tuple[float, float] = (0.0, 0.0)
        self.shape: str | None = None
        self.tables_ok = False
        self.aligned = False
        self.fresh_reportable = False     # an unconverted fresh job declaring schema 3.x: the report may go there
        self.rows: dict[int, list[np.ndarray]] = {}
        self.ff_rows: dict[int, list[np.ndarray]] = {}
        self._cache: dict[str, tuple[Any, BaseException | None]] = {}
        self.inputs = acceptance_gate.InputCapture()     # every job file is read through it (CDX-038)

    # -- plumbing ------------------------------------------------------------------------------------------------
    def _note(self, name: str, value: float, where: str, limit: float) -> None:
        current = self.largest.get(name)
        if current is None or not value <= current["value"]:      # a NaN replaces, so it shows
            self.largest[name] = {"value": float(value), "limit": float(limit), "where": where}

    def _cached(self, name: str, compute: Callable[[], Any]) -> Any:
        if name not in self._cache:
            try:
                self._cache[name] = (compute(), None)
            except Exception as exc:  # noqa: BLE001 - re-raised to every row that needs it
                self._cache[name] = (None, exc)
        value, exc = self._cache[name]
        if exc is not None:
            raise exc
        return value

    _guard = staticmethod(guard)    # every refusal becomes a failing row, never a traceback (CDX-030)

    def _needs(self, names: Sequence[str], step: Callable[[], list[Check]], *, keys: bool = False,
               tables: bool = False, aligned: bool = False) -> list[Check]:
        why = None
        if (keys or aligned) and self.keys is None:
            why = "the declared keys could not be read (identity.dataset)"
        elif (tables or aligned) and not self.tables_ok:
            why = "the tables are not usable (identity.finite)"
        elif aligned and (self.grid is None or self.shape is None):
            why = "the declared lattice could not be read (identity.dataset)"
        elif aligned and not self.aligned:
            why = "the source and fresh rows do not align (identity.points)"
        if why is not None:
            return [Check(name, False, "info", f"not run: {why}") for name in names]
        return self._guard(names, step)

    def run(self) -> list[Check]:
        checks = self._guard(["schema.declared"], lambda: [self._schemas()])
        if not checks[0].passed:
            return checks
        checks += self._guard(["identity.dataset"], lambda: [self._identity_dataset()])
        checks += self._guard(["identity.finite"], lambda: [self._load_tables()])
        checks += self._needs(["identity.points"], lambda: [self._identity_points()], keys=True, tables=True)
        checks += self._guard(["column_order.reference"], lambda: [self._order_reference()])
        checks += self._needs(["column_order.raw_tables"], lambda: [self._order_raw_tables()], tables=True)
        checks += self._needs(EXIT_ROWS, self._exit_field, aligned=True)
        checks += self._needs(["far_field.values"], lambda: [self._far_field()], aligned=True)
        checks += self._needs(["rim.zero_fill"], lambda: [self._rim()], aligned=True)
        checks += self._needs(["powers.raw_records"], lambda: [self._raw_records()], keys=True)
        for name, step in (("powers.dark", self._dark), ("powers.outgoing", self._outgoing), ("powers.t", self._t),
                           ("powers.ingoing", self._ingoing), ("powers.abs_re_s", self._abs_re_s),
                           ("powers.poynting", self._poynting)):
            checks += self._needs([name], lambda step=step: [step()], aligned=True)
        checks += self._guard(["convergence"], lambda: [self._convergence()])
        checks += self._guard(["binding.inputs"], lambda: [self._binding_inputs()])
        return checks

    def _binding_inputs(self) -> Check:
        problems: list[str] = []
        for path in acceptance_gate.evidence_files("reexport_check", self.fresh.root, self.source.root,
                                                   self.fresh.sidecar, self.poynting):
            try:
                self.inputs.digest(path)
            except OSError as exc:
                problems.append(f"{path} is required evidence and is missing or unreadable ({exc})")
            except acceptance_gate.InputChanged:
                pass                                     # in self.inputs.problems
        problems = list(dict.fromkeys(self.inputs.problems + problems))
        return _row("binding.inputs", "every file read once and unchanged until the end of the check, every evidence "
                    "file present and hashed", problems, f"{len(self.inputs.hashes)} files bound")

    # -- 0. declared schemas -------------------------------------------------------------------------------------
    def _declaration(self, job: _Job, problems: list[str]) -> object:
        sidecars = sorted(job.root.glob("*.dataset.json"))
        if len(sidecars) != 1:
            names = f": {[p.name for p in sidecars]}" if sidecars else ""
            problems.append(f"the {job.label} job holds {len(sidecars)} dataset sidecars (*.dataset.json), not 1{names}")
            return None
        try:
            job.sidecar = _read_json(sidecars[0], f"the {job.label} sidecar", read_text=self.inputs.read_text)
        except _Refused as exc:
            problems.append(str(exc))
            return None
        if "schema_version" not in job.sidecar:
            problems.append(f"the {job.label} sidecar {sidecars[0].name} declares no schema_version")
            return None
        return job.sidecar["schema_version"]

    def _contradictions(self) -> list[str]:
        problems: list[str] = []
        for job in (self.source, self.fresh):
            version = job.sidecar["schema_version"]
            number, columns = DECLARES[version]
            try:
                job.manifest = _read_json(job.root / "manifest.json", f"the {job.label} manifest",
                                          read_text=self.inputs.read_text)
            except _Refused as exc:
                problems.append(str(exc))
                continue
            recorded = _get(job.manifest, "config", "output", "schema", where="", default=None)
            declares = type(recorded) is int and recorded == number      # config.py records the integer 1 or 3
            # Only a schema-1 source may predate output.schema (the 2025 R2 jobs); a 3.0 job always records 3.
            if not declares and (job is self.fresh or recorded is not None or number != 1):
                problems.append(f"the {job.label} manifest's config.output.schema is {recorded!r}, which contradicts "
                                f"its {version!r} sidecar (a schema-{number} run records {number})")
            if _get(job.sidecar, "exit_field", "columns", where="", default=None) != list(columns):
                problems.append(f"the {job.label} sidecar's exit_field.columns are not the {version} waveguide columns")
            if _get(job.sidecar, "far_field", "columns", where="", default=None) != list(schema.FAR_FIELD_COLUMNS):
                problems.append(f"the {job.label} sidecar's far_field.columns are not the far-field columns")
            for ephi in (0, 1):
                for name, expected in (("waveguide.csv", columns), ("far_field.csv", schema.FAR_FIELD_COLUMNS)):
                    try:
                        path = job.csv(ephi, name)
                        header = list(self.inputs.parse(path, lambda f: pd.read_csv(f, nrows=0)).columns)
                    except (_Refused, OSError, ValueError) as exc:
                        problems.append(f"the {job.label} {name} of Ephi={ephi} is unreadable: {exc}")
                        continue
                    if header != list(expected):
                        problems.append(f"the {job.label} {path.parent.name}/{name} header {header} contradicts its "
                                        f"{version!r} sidecar, which declares {list(expected)}")
        return problems

    def _schemas(self) -> Check:
        problems: list[str] = []
        declared: dict[str, object] = {}
        for job in (self.source, self.fresh):
            version = declared[job.label] = self._declaration(job, problems)
            if not job.sidecar:
                continue
            # The conversion mark first, before any root manifest is looked for: a converted dataset has none (OR-062).
            mark = _conversion_mark(job.sidecar)
            if mark is not None:
                problems.append(f"the {job.label} sidecar {mark}: a converted dataset is not a job the runner wrote, "
                                f"and is never compared as the {job.label} job")
            elif _major(version) == INTERIM_MAJOR:
                problems.append(f"the {job.label} sidecar declares {version!r}, the interim 2.x format, which no "
                                f"checker reads: convert the dataset to 3.0 first with {CONVERT_COMMAND}")
            elif job is self.fresh and _major(version) == FRESH_MAJOR:
                self.fresh_reportable = True
        sv, fv = declared["source"], declared["fresh"]
        if sv not in SOURCE_SCHEMAS or fv != FRESH_SCHEMA:
            problems.insert(0, f"source declares {sv!r}, fresh declares {fv!r}: the supported comparison is "
                               f"{SUPPORTED}")
        if not problems:
            problems += self._contradictions()
        detail = "; ".join(problems) if problems else (f"source {sv!r} -> fresh {fv!r} from their sidecars; "
                                                       "manifests and CSV headers agree")
        return Check("schema.declared", not problems, "fail", detail,
                     {"source": sv, "fresh": fv, "supported": SUPPORTED, "failures": problems})

    # -- 1. identity -----------------------------------------------------------------------------------------------
    @staticmethod
    def _declared_axes(sidecar: dict, where: str) -> tuple[list[float], list[float]]:
        axes = []
        for name in ("incident_phi_deg", "incident_theta_deg"):
            values = _get(sidecar, "excitation", name, where=where)
            if not isinstance(values, list) or not values:
                raise _Refused(f"{where}'s excitation.{name} must be a non-empty list, got {values!r}")
            numbers = [_number(v, f"{where}'s excitation.{name}") for v in values]
            ordered = sorted(numbers)
            if any(b - a <= KEY_DEG for a, b in zip(ordered, ordered[1:])):
                raise _Refused(f"{where}'s excitation.{name} repeats a value: {numbers}")
            axes.append(numbers)
        return axes[0], axes[1]

    def _identity_dataset(self) -> Check:
        s, f = self.source.sidecar, self.fresh.sidecar
        phis, thetas = self._declared_axes(f, "the fresh sidecar")
        self.keys = [(p, t) for p in phis for t in thetas]
        self.theta_list = thetas
        problems: list[str] = []
        try:
            src_phis, src_thetas = self._declared_axes(s, "the source sidecar")
            for name, a, b in (("incident_phi_deg", src_phis, phis), ("incident_theta_deg", src_thetas, thetas)):
                if len(a) != len(b) or any(abs(x - y) > KEY_DEG for x, y in zip(a, b)):
                    problems.append(f"declared {name}: source {a}, fresh {b}")
        except _Refused as exc:
            problems.append(str(exc))
        for name in ("dataset_id", "frequency_label"):
            if s.get(name) != f.get(name) or not isinstance(f.get(name), str):
                problems.append(f"{name}: source {s.get(name)!r}, fresh {f.get(name)!r}")
        if not _same_value(s.get("frequency_ghz"), f.get("frequency_ghz"), rel=0.0):
            problems.append(f"frequency_ghz: source {s.get('frequency_ghz')!r}, fresh {f.get('frequency_ghz')!r}")

        grid_s = _get(s, "exit_field", "grid", where="the source sidecar")
        grid_f = _get(f, "exit_field", "grid", where="the fresh sidecar")
        for axis in ("y_e", "z_e"):
            for name in ("min", "max"):
                a = _number(_get(grid_s, axis, name, where="the source exit_field.grid"), f"source grid {axis}.{name}")
                b = _number(_get(grid_f, axis, name, where="the fresh exit_field.grid"), f"fresh grid {axis}.{name}")
                if abs(a - b) > COORD_M:
                    problems.append(f"exit_field.grid.{axis}.{name}: source {a!r} m, fresh {b!r} m")
            if _get(grid_s, axis, "count", where="the source exit_field.grid") != _get(
                    grid_f, axis, "count", where="the fresh exit_field.grid"):
                problems.append(f"exit_field.grid.{axis}.count: source {grid_s[axis]['count']!r}, "
                                f"fresh {grid_f[axis]['count']!r}")
        try:
            self.grid = dataset_v2.declared_grid(grid_f, "the fresh sidecar's exit_field.grid")
        except dataset_v2.DatasetV2Error as exc:
            raise _Refused(str(exc)) from exc
        self.h_m = (float(grid_f["y_e"]["step"]), float(grid_f["z_e"]["step"]))   # validated by declared_grid

        cs_s = _get(s, "exit_field", "cross_section", where="the source sidecar")
        cs_f = _get(f, "exit_field", "cross_section", where="the fresh sidecar")
        if not _same_value(cs_s, cs_f):
            problems.append(f"exit_field.cross_section: source {cs_s!r}, fresh {cs_f!r}")
        shape = cs_f.get("shape") if isinstance(cs_f, Mapping) else None
        if shape not in dataset_v2.QUADRATURE_BY_SHAPE:
            raise _Refused(f"the fresh cross-section shape {shape!r} is not one of "
                           f"{sorted(dataset_v2.QUADRATURE_BY_SHAPE)}")
        self.shape = shape
        quadrature = _get(f, "exit_field", "quadrature", where="the fresh sidecar", default=None)
        if quadrature != dataset_v2.QUADRATURE_BY_SHAPE[self.shape]:
            problems.append(f"the fresh exit_field.quadrature {quadrature!r} is not the {self.shape}'s "
                            f"{dataset_v2.QUADRATURE_BY_SHAPE[self.shape]!r}")
        retained = [_get(j.sidecar, "exit_field", "points_per_key_retained", where=f"the {j.label} sidecar")
                    for j in (self.source, self.fresh)]
        if retained[0] != retained[1]:
            problems.append(f"exit_field.points_per_key_retained: source {retained[0]!r}, fresh {retained[1]!r}")

        source_sha = self.inputs.digest(self.source.root / "manifest.json")
        reexport = _get(f, "provenance", "reexport", where="the fresh sidecar", default=None)
        if not isinstance(reexport, Mapping):
            problems.append("the fresh sidecar has no provenance.reexport: it is not a re-export")
        elif reexport.get("source_manifest_sha256") != source_sha:
            problems.append(f"the fresh sidecar's provenance.reexport.source_manifest_sha256 "
                            f"{reexport.get('source_manifest_sha256')!r} is not the source manifest's {source_sha}: "
                            "the fresh job was not re-exported from this source")
        return _row("identity.dataset", "same dataset, frequency, keys, lattice and cross-section; the fresh job "
                    "re-exports this source", problems,
                    f"{f.get('dataset_id')} at {f.get('frequency_label')}, {len(self.keys)} keys, {self.shape} lattice "
                    f"{self.grid.counts[1]} x {self.grid.counts[2]}, {retained[1]} points per key")

    def _load_tables(self) -> Check:
        problems: list[str] = []
        for job in (self.source, self.fresh):
            for ephi in (0, 1):
                for name, store in (("waveguide.csv", job.waveguide), ("far_field.csv", job.far_field)):
                    path = job.csv(ephi, name)
                    where = f"the {job.label} {path.parent.name}/{name}"
                    frame = self.inputs.parse(path, pd.read_csv)
                    try:
                        numeric = frame.iloc[:, 1:].to_numpy(dtype=float)
                    except (TypeError, ValueError) as exc:
                        problems.append(f"{where} holds non-numeric values: {exc}")
                        continue
                    bad = ~np.isfinite(numeric)
                    if bad.any():
                        i, j = (int(v) for v in np.argwhere(bad)[0])
                        problems.append(f"{where} holds {int(bad.sum())} non-finite values, the first in "
                                        f"{frame.columns[j + 1]} on row {i}, at "
                                        f"{key_text((numeric[i, 1], numeric[i, 2]))}")
                        continue
                    store[ephi] = np.column_stack([np.full(len(frame), np.nan), numeric])
                    job.freq_labels[(name, ephi)] = set(frame.iloc[:, 0].astype(str))
        self.tables_ok = not problems
        return _row("identity.finite", "every value of the four CSVs of both jobs numeric and finite", problems,
                    "all finite")

    def _identity_points(self) -> Check:
        problems: list[str] = []
        aligned = True
        label = self.fresh.sidecar.get("frequency_label")
        retained = self.fresh.sidecar["exit_field"]["points_per_key_retained"]
        keys = self.keys
        worst, worst_where = 0.0, "every row"
        for ephi in (0, 1):
            for kind, tables in (("waveguide", (self.source.waveguide, self.fresh.waveguide)),
                                 ("far_field", (self.source.far_field, self.fresh.far_field))):
                src, fresh = tables[0][ephi], tables[1][ephi]
                where = f"{kind} Ephi={ephi}"
                for job in (self.source, self.fresh):
                    labels = job.freq_labels[(f"{kind}.csv", ephi)]
                    if labels != {label}:
                        problems.append(f"the {job.label} {where} Freq labels {sorted(labels)}, not {label!r}")
                for job, table in ((self.source, src), (self.fresh, fresh)):
                    if not np.all(table[:, _WG["Ephi"]] == ephi):
                        problems.append(f"the {job.label} {where} Ephi column is not {ephi} on every row")
                if len(src) != len(fresh):
                    problems.append(f"{where}: the source has {len(src)} rows, the fresh {len(fresh)}")
                    aligned = False
                    continue
                index_s = dataset_v2.key_index(src[:, _WG["IWavePhi"]], src[:, _WG["IWaveTheta"]], keys)
                index_f = dataset_v2.key_index(fresh[:, _WG["IWavePhi"]], fresh[:, _WG["IWaveTheta"]], keys)
                if (index_f < 0).any() or (index_s < 0).any():
                    problems.append(f"{where}: rows at keys outside the declared grid, or within the key tolerance of "
                                    "two declared keys")
                    aligned = False
                    continue
                if not np.array_equal(index_s, index_f):
                    i = int(np.flatnonzero(index_s != index_f)[0])
                    problems.append(f"{where}: the keys differ from row {i} on (source {key_text(keys[index_s[i]])}, "
                                    f"fresh {key_text(keys[index_f[i]])})")
                    aligned = False
                    continue
                rows = [np.flatnonzero(index_f == k) for k in range(len(keys))]
                empty = [keys[k] for k, r in enumerate(rows) if r.size == 0]
                if empty:
                    problems.append(f"{where}: no rows at the declared {key_text(empty[0])}")
                    aligned = False
                    continue
                if kind == "waveguide":
                    self.rows[ephi] = rows
                    for k, r in enumerate(rows):
                        if r.size != retained:
                            problems.append(f"{_where(ephi, keys[k])}: {r.size} exit points, the sidecar declares "
                                            f"{retained}")
                    diff = np.abs(src[:, XYZ] - fresh[:, XYZ])
                    i, axis = (int(v) for v in np.unravel_index(int(np.argmax(diff)), diff.shape))
                    if diff[i, axis] > worst:
                        worst, worst_where = float(diff[i, axis]), f"{_where(ephi, keys[index_f[i]])}, {'XYZ'[axis]}"
                    if not diff[i, axis] <= COORD_M:
                        start = int(rows[index_f[i]][0])
                        problems.append(f"{_where(ephi, keys[index_f[i]])}: exit point {i - start} of the key moved "
                                        f"{diff[i, axis]:.3g} m in {'XYZ'[axis]} (limit {COORD_M:g} m)")
                else:
                    self.ff_rows[ephi] = rows
                    angles = np.abs(src[:, _FF["Phi"]:_FF["Theta"] + 1] - fresh[:, _FF["Phi"]:_FF["Theta"] + 1])
                    if not np.all(angles <= KEY_DEG):
                        i = int(np.flatnonzero(~np.all(angles <= KEY_DEG, axis=1))[0])
                        problems.append(f"far field {_where(ephi, keys[index_f[i]])}: the (Phi, Theta) of row {i} "
                                        f"differ by {float(angles[i].max()):.3g} deg")
        self.aligned = aligned
        self._note("points_m", worst, worst_where, COORD_M)
        return _row("identity.points", f"exit points X, Y, Z equal to {COORD_M:g} m and far-field angles to "
                    f"{KEY_DEG:g} deg, row by row in the same order", problems,
                    f"every row matches, the largest exit-point difference {worst:.3g} m")

    # -- 2. column order -------------------------------------------------------------------------------------------
    def _is_reference_dataset(self) -> bool:
        f = self.fresh.sidecar
        return (f.get("dataset_id") == dataset_v2.REFERENCE_DATASET
                and _same_value(f.get("frequency_ghz"), dataset_v2.REFERENCE_GHZ, rel=0.0))

    def _order_block(self) -> tuple[str, dict]:
        block = _get(self.fresh.sidecar, "exit_field", "column_order_check", where="the fresh sidecar")
        if not isinstance(block, Mapping) or block.get("rule") != dataset_v2.ORDER_RULE \
                or block.get("method") not in dataset_v2.ORDER_METHODS or not isinstance(block.get("reference"), Mapping):
            raise _Refused(f"the fresh exit_field.column_order_check must hold rule {dataset_v2.ORDER_RULE!r}, a method "
                           f"in {dataset_v2.ORDER_METHODS} and a reference object")
        return block["method"], dict(block["reference"])

    def _order_reference(self) -> Check:
        method, reference = self._order_block()
        provenance = _get(self.fresh.sidecar, "provenance", where="the fresh sidecar")
        aedt, pyaedt = provenance.get("aedt_version"), provenance.get("pyaedt_version")
        problems: list[str] = []
        try:
            dataset_v2.check_reference_compatible(reference, aedt, pyaedt, REPO_ROOT)
        except dataset_v2.DatasetV2Error as exc:
            problems.append(str(exc))
        if method == "reference" and not self._is_reference_dataset():
            problems.append(f"method 'reference' on {self.fresh.sidecar.get('dataset_id')!r} at "
                            f"{self.fresh.sidecar.get('frequency_ghz')!r} GHz: only {dataset_v2.REFERENCE_DATASET} at "
                            f"{dataset_v2.REFERENCE_GHZ:g} GHz measures the reference")
        return _row("column_order.reference", "the embedded reference complete, passed, and from this checkout's "
                    "exporter files and the job's AEDT / PyAEDT (HF-041, HF-052)", problems,
                    f"method {method!r}, AEDT {aedt!r}, PyAEDT {pyaedt!r}")

    @staticmethod
    def _case_values(table: np.ndarray, phi: float, theta: float) -> np.ndarray:
        mask = dataset_v2.key_index(table[:, _WG["IWavePhi"]], table[:, _WG["IWaveTheta"]], [(phi, theta)]) == 0
        return table[mask, FIELDS]

    def _order_raw_tables(self) -> Check:
        rule = "the reference job's kept raw tables reproduce its cases; the source's raw fields pass the same rule"
        if not self._is_reference_dataset():
            return Check("column_order.raw_tables", True, "info",
                         f"not the column-order reference ({dataset_v2.REFERENCE_DATASET} at "
                         f"{dataset_v2.REFERENCE_GHZ:g} GHz): exit_field.values compares its slots by position")
        method, reference = self._order_block()
        problems: list[str] = []
        notes: list[str] = []
        if method == "reference":
            raw = {}
            for ephi in (0, 1):
                path = self.fresh.root / "scratch" / f"column_order_reference_Ephi{ephi}.csv"
                expected = _get(reference, "raw_table_sha256", str(ephi), where="the embedded reference")
                if not path.is_file():
                    problems.append(f"the reference job keeps no raw table {path}")
                    continue
                frame = self.inputs.parse(path, pd.read_csv)     # the hash below is of the bytes parsed
                if self.inputs.recorded(path) != expected:
                    problems.append(f"{path.name} does not hash to the reference's raw_table_sha256[{ephi!r}]")
                    continue
                if list(frame.columns) != list(schema.WAVEGUIDE_COLUMNS):
                    problems.append(f"{path.name} does not carry the 1.0 columns it was hashed with")
                    continue
                raw[ephi] = np.column_stack([np.full(len(frame), np.nan), frame.iloc[:, 1:].to_numpy(dtype=float)])
            for case in _get(reference, "cases", where="the embedded reference"):
                ephi, phi, theta = case["ephi"], case["phi_deg"], case["theta_deg"]
                if ephi not in raw:
                    continue
                got = dataset_v2.order_case(self._case_values(raw[ephi], phi, theta), ephi, phi, theta)
                for name in ("energy_fraction_12", "energy_fraction_2", "slot2_over_slot4", "discriminating",
                             "passed"):
                    if not _same_value(got[name], case[name]):
                        problems.append(f"{_where(ephi, (phi, theta))}: the kept raw table gives {name} "
                                        f"{got[name]!r}, the reference records {case[name]!r}")
            notes.append("the kept raw tables reproduce both cases")
        else:
            notes.append("method 'shared_exporter' keeps no raw tables")
        cases = []
        for ephi, phi, theta in dataset_v2.REFERENCE_CASES:
            values = self._case_values(self.source.waveguide[ephi], phi, theta)
            if values.shape[0] == 0:
                problems.append(f"the source has no rows at {_where(ephi, (phi, theta))}")
                continue
            case = dataset_v2.order_case(values, ephi, phi, theta)
            cases.append(case)
            if not case["passed"]:
                problems.append(f"the source's raw fields at {_where(ephi, (phi, theta))} fail the rule: (P1+P2)/P = "
                                f"{case['energy_fraction_12']:.6g}, P2/P = {case['energy_fraction_2']:.6g}, P2/P4 = "
                                f"{case['slot2_over_slot4']!r}")
        if cases and not any(c["discriminating"] for c in cases):
            problems.append("no source case discriminates (P2/P below "
                            f"{dataset_v2.DISCRIMINATING_FRACTION_2_MIN:g} in both)")
        notes.append("the source's raw fields pass the rule with "
                     f"{sum(c['discriminating'] for c in cases)} discriminating case(s)")
        return _row("column_order.raw_tables", rule, problems, "; ".join(notes), {"source_cases": cases})

    # -- 3. exit field -----------------------------------------------------------------------------------------------
    def _exit_field(self) -> list[Check]:
        raw, _ = self._raw_powers(self.fresh)
        ai = self._ai()
        dark_fail, value_fail = [], []
        dark_records, zero_sources = [], []
        compared = 0
        for ephi in (0, 1):
            src, fresh = self.source.waveguide[ephi], self.fresh.waveguide[ephi]
            for k, key in enumerate(self.keys):
                where = _where(ephi, key)
                r = self.rows[ephi][k]
                s, f = src[r, FIELDS], fresh[r, FIELDS]
                powers = raw.get((ephi, k))
                dark = None if powers is None else dataset_v2.is_dark(powers[1], ai)
                if dark:
                    dark_records.append([ephi, *key])
                s_max = float(np.max(np.abs(s)))
                if s_max == 0.0:
                    # No scale to compare against: the record must be dark by the fresh |Re S| and exactly zero.
                    zero_sources.append([ephi, *key])
                    if dark is False:
                        dark_fail.append(f"{where}: the source's six exit-field columns are all zero, so the record "
                                         f"must be dark, but the fresh |Re S| {powers[1]!r} W is above "
                                         f"{DARK_REL:g} A I")
                    if np.any(f != 0.0):
                        dark_fail.append(f"{where}: a zero source must come back exactly zero; the largest fresh "
                                         f"|value| is {float(np.max(np.abs(f)))!r}")
                    continue
                compared += 1
                dev = float(np.max(np.abs(f - s))) / s_max
                self._note("exit_field", dev, where, self.eps)
                if not dev <= self.eps:
                    value_fail.append(f"{where}: |fresh - source| reaches {dev:.3g} of max |source| (limit "
                                      f"{self.eps:g})")
        return [
            _row("exit_field.dark", f"a source whose six exit-field columns are all zero needs a record dark by the "
                 f"fresh |Re S| (<= {DARK_REL:g} A I) whose values are exactly zero (OR-038, OR-062)", dark_fail,
                 f"{len(dark_records)} records dark by |Re S|, {len(zero_sources)} zero sources{self._unchecked(raw)}",
                 {"dark_records": dark_records, "zero_source_records": zero_sources}),
            _row("exit_field.values", f"|fresh - source| <= {self.eps:g} max |source| over the six slots, by position, "
                 "both as exported with no factor (CDX-026, OR-062)", value_fail, f"{compared} records"),
        ]

    # -- 4. far field ------------------------------------------------------------------------------------------------
    def _far_field(self) -> Check:
        problems: list[str] = []
        compared = 0
        for ephi in (0, 1):
            src, fresh = self.source.far_field[ephi], self.fresh.far_field[ephi]
            for k, key in enumerate(self.keys):
                where = _where(ephi, key)
                r = self.ff_rows[ephi][k]
                s, f = src[r, FAR_VALUES], fresh[r, FAR_VALUES]
                compared += 1
                s_max = float(np.max(np.abs(s)))
                if s_max == 0.0:
                    if np.any(f != 0.0):
                        problems.append(f"{where}: a zero source far field must come back exactly zero; the largest "
                                        f"fresh |value| is {float(np.max(np.abs(f)))!r}")
                    continue
                dev = float(np.max(np.abs(f - s))) / s_max
                self._note("far_field", dev, where, self.eps)
                if not dev <= self.eps:
                    problems.append(f"{where}: |fresh - source| reaches {dev:.3g} of max |source|")
        return _row("far_field.values", f"stored far field not rescaled (W = 1): |fresh - source| <= {self.eps:g} "
                    "max |source|, a zero source exactly zero", problems, f"{compared} records")

    # -- 5. rim ------------------------------------------------------------------------------------------------------
    def _rim_counts(self, job: _Job) -> dict[tuple[int, int], int]:
        per_key = _get(job.manifest, "exit_field", "rim", "per_key", where=f"the {job.label} manifest")
        out = {}
        for ephi in (0, 1):
            where = f"the {job.label} manifest's exit_field.rim.per_key[{str(ephi)!r}]"
            found = _strict(per_key.get(str(ephi)) if isinstance(per_key, Mapping) else None, self.keys, where,
                            key_of=_rim_key)
            for k, record in found.items():
                n = _integer(record.get("unsolved_inside_zeroed"), f"{where} at {key_text(self.keys[k])}")
                if n < 0:
                    raise _Refused(f"{where} at {key_text(self.keys[k])}: a negative zero-fill count {n}")
                out[(ephi, k)] = n
        return out

    def _rim(self) -> Check:
        if self.shape != "disc":
            return Check("rim.zero_fill", True, "info", f"a {self.shape}: the rim rule (HF-029) applies to discs only")
        source_counts, fresh_counts = self._rim_counts(self.source), self._rim_counts(self.fresh)
        records, order = self._fresh_records()
        problems: list[str] = []
        totals = {"0": 0, "1": 0}
        exempt = []
        for ephi in (0, 1):
            src, fresh = self.source.waveguide[ephi], self.fresh.waveguide[ephi]
            for k, key in enumerate(self.keys):
                where = _where(ephi, key)
                r = self.rows[ephi][k]
                if fresh_counts[(ephi, k)] != source_counts[(ephi, k)]:
                    problems.append(f"{where}: the fresh job zero-filled {fresh_counts[(ephi, k)]} points, the "
                                    f"source {source_counts[(ephi, k)]}")
                zero = np.all(src[r, FIELDS] == 0.0, axis=1)
                if zero.all() and records.dark[ephi][order[k]]:
                    # A zero-source record the fresh sidecar declares dark: every row is zero, so the all-zero rows
                    # cannot tell the zero-filled points apart and are not counted; they still come back exactly zero.
                    exempt.append([ephi, *key])
                else:
                    n = int(zero.sum())
                    totals[str(ephi)] += n
                    if n != source_counts[(ephi, k)]:
                        problems.append(f"{where}: the source holds {n} all-zero exit points, its manifest records "
                                        f"{source_counts[(ephi, k)]} zero-filled points")
                back = fresh[r[zero], FIELDS]
                if np.any(back != 0.0):
                    problems.append(f"{where}: {int(np.any(back != 0.0, axis=1).sum())} of the source's "
                                    f"{int(zero.sum())} all-zero points come back nonzero (largest |value| "
                                    f"{float(np.max(np.abs(back)))!r})")
        exempted = f"; {len(exempt)} zero-source dark records exempt from the all-zero count" if exempt else ""
        return _row("rim.zero_fill", "the source's zero-filled points come back exactly zero and the zero-fill counts "
                    "match per key and polarization; a zero-source record the fresh sidecar declares dark is exempt "
                    "from the count only (HF-029)", problems,
                    f"{totals['0']} (Ephi=0) and {totals['1']} (Ephi=1) zero-filled points{exempted}",
                    {"zero_filled": totals, "zero_source_records_exempt": exempt})

    # -- 6. powers ---------------------------------------------------------------------------------------------------
    def _ai(self) -> float:
        ai = _number(_get(self.fresh.sidecar, "excitation", "incoming_power_w", where="the fresh sidecar"),
                     "the fresh sidecar's excitation.incoming_power_w (A I)")
        if ai <= 0.0:
            raise _Refused(f"A I must be positive, got {ai!r} W")
        return ai

    def _raw_powers(self, job: _Job) -> tuple[dict[tuple[int, int], tuple[float, float]], list[str]]:
        """``job``'s manifest's raw powers, (signed flux, |Re S|) by (Ephi, key position), and what is wrong with
        them; a record that is not usable is left out and named."""
        def parse() -> tuple[dict[tuple[int, int], tuple[float, float]], list[str]]:
            where = f"the {job.label} manifest's exit_field.raw_powers_per_key"
            found, problems = _match_records(
                _get(job.manifest, "exit_field", "raw_powers_per_key", where=f"the {job.label} manifest"),
                self.keys, where, polarized=True)
            out = {}
            for k, record in sorted(found.items()):
                polarizations = record.get("polarizations")
                if not isinstance(polarizations, Mapping):
                    problems.append(f"{where} at {key_text(self.keys[k])}: polarizations must be an object with "
                                    "'0' and '1'")
                    continue
                extra = sorted(set(polarizations) - {"0", "1"})
                if extra:
                    problems.append(f"{where} at {key_text(self.keys[k])}: unexpected polarizations {extra}")
                for ephi in (0, 1):
                    at = f"the {job.label} raw powers of {_where(ephi, self.keys[k])}"
                    if str(ephi) not in polarizations:
                        problems.append(f"{at} are missing")
                        continue
                    try:
                        flux = _number(_get(polarizations[str(ephi)], "exit_flux_re_s_dot_n_w", where=at),
                                       f"{at}: exit_flux_re_s_dot_n_w")
                        absolute = _number(_get(polarizations[str(ephi)], "outgoing_power_abs_re_s_w", where=at),
                                           f"{at}: outgoing_power_abs_re_s_w")
                    except _Refused as exc:
                        problems.append(str(exc))
                        continue
                    if absolute < 0.0:
                        problems.append(f"{at}: |Re S| integral {absolute!r} W is negative")
                        continue
                    out[(ephi, k)] = (flux, absolute)
            return out, problems
        return self._cached(f"raw.{job.label}", parse)

    def _source_is_3(self) -> bool:
        return self.source.sidecar.get("schema_version") == "3.0"

    def _fresh_records(self) -> tuple[dataset_v2.Records, list[int]]:
        """The fresh sidecar's records (``dataset_v2.records``) and, for each declared key in ``self.keys`` order, its
        position in ``records.keys``; a sidecar whose records cannot be read refuses the row."""
        def parse() -> tuple[dataset_v2.Records, list[int]]:
            try:
                records = dataset_v2.records(self.fresh.sidecar, "the fresh sidecar")
            except dataset_v2.DatasetV2Error as exc:
                raise _Refused(str(exc)) from exc
            order = [dataset_v2.key_position(records.keys, *key) for key in self.keys]
            if None in order:
                missing = self.keys[order.index(None)]
                raise _Refused(f"the fresh sidecar's records lack the declared {key_text(missing)}")
            return records, order
        return self._cached("records", parse)

    def _unchecked(self, raw: Mapping) -> str:
        missing = 2 * len(self.keys) - len(raw)
        return f"; {missing} records without a raw power record not checked (powers.raw_records)" if missing else ""

    def _raw_records(self) -> Check:
        raw, found = self._raw_powers(self.fresh)
        problems = list(found)
        try:
            records, order = self._fresh_records()
        except _Refused as exc:
            problems.append(str(exc))
        else:
            for (ephi, k), (flux, _) in sorted(raw.items()):
                side = records.flux_w[ephi][order[k]]
                if side is None or not abs(side - flux) <= STORED_REL * abs(flux):
                    problems.append(f"{_where(ephi, self.keys[k])}: the fresh sidecar's exit_flux_re_s_dot_n_w "
                                    f"{side!r} W is not the fresh manifest's raw flux {flux!r} W")
        summary = f"{len(raw)} fresh records"
        if self._source_is_3():
            source_raw, source_problems = self._raw_powers(self.source)
            problems += source_problems
            summary += f", {len(source_raw)} source records"
        return _row("powers.raw_records", "one finite signed flux and |Re S| >= 0 per declared key and polarization in "
                    "the fresh manifest's exit_field.raw_powers_per_key, and in a 3.0 source's; the fresh sidecar's "
                    f"exit_flux_re_s_dot_n_w equal to the fresh raw flux to {STORED_REL:g} (OR-062)", problems, summary)

    def _dark(self) -> Check:
        raw, _ = self._raw_powers(self.fresh)
        records, order = self._fresh_records()
        ai = self._ai()
        problems = []
        for (ephi, k), (_, absolute) in sorted(raw.items()):
            computed, declared = dataset_v2.is_dark(absolute, ai), records.dark[ephi][order[k]]
            if computed != declared:
                problems.append(f"{_where(ephi, self.keys[k])}: the fresh |Re S| {absolute!r} W is "
                                f"{'' if computed else 'not '}at or below {DARK_REL:g} A I, but the sidecar's dark is "
                                f"{declared}")
        n_dark = sum(1 for _, absolute in raw.values() if dataset_v2.is_dark(absolute, ai))
        return _row("powers.dark", f"the fresh sidecar's dark<p> equal to |Re S| <= {DARK_REL:g} A I = "
                    f"{DARK_REL * ai:.6g} W, |Re S| from the fresh manifest (OR-038, OR-062)", problems,
                    f"{n_dark} dark of {len(raw)} records{self._unchecked(raw)}")

    def _outgoing(self) -> Check:
        raw, _ = self._raw_powers(self.fresh)
        ai = self._ai()
        problems = []
        for (ephi, k), (_, absolute) in sorted(raw.items()):
            where = _where(ephi, self.keys[k])
            stored = self.fresh.waveguide[ephi][self.rows[ephi][k], OUTGOING]
            # The |Re S| preserved in the manifest decides, never the stored value or a flag (OR-038, OR-062).
            if dataset_v2.is_dark(absolute, ai):
                nonzero = stored != 0.0
                if nonzero.any():
                    problems.append(f"{where}: the fresh |Re S| {absolute!r} W is dark, so OutgoingPower is 0 on every "
                                    f"row; {int(nonzero.sum())} rows hold up to {float(np.max(np.abs(stored)))!r} W")
            else:
                dev = float(np.max(np.abs(stored - absolute)))
                if not dev <= STORED_REL * absolute:
                    problems.append(f"{where}: OutgoingPower differs from the fresh |Re S| {absolute!r} W by up to "
                                    f"{dev:.3g} W")
        return _row("powers.outgoing", "stored OutgoingPower exactly 0 on every row of a record dark by the fresh "
                    f"|Re S| (OR-038), equal to the fresh manifest's |Re S| to {STORED_REL:g} on every row otherwise (OR-062)",
                    problems, f"{len(raw)} records{self._unchecked(raw)}")

    def _t(self) -> Check:
        records, order = self._fresh_records()
        problems: list[str] = []
        for ephi in (0, 1):
            table = self.fresh.waveguide[ephi]
            index = np.full(len(table), -1)
            for k, r in enumerate(self.rows[ephi]):
                index[r] = order[k]
            found = compare.key_power_problems(table[:, OUTGOING], table[:, INGOING], records, index, ephi,
                                               "the fresh waveguide.csv")
            problems += [found[record] for record in sorted(found)]
        return _row("powers.t", f"the fresh sidecar's t = OutgoingPower / IngoingPower to {compare.POWER_REL:g}, with "
                    "OutgoingPower finite, positive and the same on every row of a lit record, and exactly 0 on every "
                    "row of a dark one, whose t is 0 (compare.key_power_problems; OR-038, OR-062)", problems,
                    f"{2 * len(self.keys)} records")

    def _ingoing(self) -> Check:
        ai = self._ai()
        problems = []
        for job in (self.source, self.fresh):
            for ephi in (0, 1):
                table = job.waveguide[ephi]
                rel = np.abs(table[:, INGOING] - ai) / ai
                if not np.all(rel <= STORED_REL):
                    i = int(np.argmax(rel))
                    key = (float(table[i, _WG["IWavePhi"]]), float(table[i, _WG["IWaveTheta"]]))
                    problems.append(f"the {job.label} {_where(ephi, key)}: IngoingPower {float(table[i, INGOING])!r} "
                                    f"W against A I = {ai!r} W")
        return _row("powers.ingoing", f"IngoingPower = A I on every row of both jobs, to {STORED_REL:g} (OR-034)",
                    problems, f"A I = {ai!r} W")

    def _abs_re_s(self) -> Check:
        raw, _ = self._raw_powers(self.fresh)
        floor = DARK_REL * self._ai()
        from_manifest = self._source_is_3()
        source_raw = self._raw_powers(self.source)[0] if from_manifest else {}
        against = ("the source manifest's raw |Re S| (a 3.0 source; on dark keys too, where both jobs store "
                   "OutgoingPower 0)" if from_manifest else "the source's OutgoingPower (a 1.0 source)")
        problems = []
        missing = 0
        for (ephi, k), (_, absolute) in sorted(raw.items()):
            where = _where(ephi, self.keys[k])
            if from_manifest:
                if (ephi, k) not in source_raw:
                    missing += 1
                    continue
                source = source_raw[(ephi, k)][1]
            else:
                source = float(self.source.waveguide[ephi][self.rows[ephi][k][0], OUTGOING])
            diff = abs(absolute - source)
            self._note("abs_re_s", _relative(absolute, source) if diff > floor else 0.0, where, ABS_RE_S_REL)
            if not diff <= max(ABS_RE_S_REL * abs(source), floor):
                problems.append(f"{where}: the fresh |Re S| {absolute!r} W against {source!r} W (relative difference "
                                f"{_relative(absolute, source):.3g})")
        unchecked = self._unchecked(raw) + (f"; {missing} records without a source raw power record not checked "
                                            "(powers.raw_records)" if missing else "")
        return _row("powers.abs_re_s", f"the fresh |Re S| (raw_powers_per_key) equals {against} to {ABS_RE_S_REL:g} "
                    f"relative (absolute {DARK_REL:g} A I at zero), as step 8b compared them; a changed definition of "
                    "either shows here", problems, f"{len(raw) - missing} records{unchecked}")

    def _poynting(self) -> Check:
        rule = (f"the fresh raw flux equals step 8b's flux_z_w to {POYNTING_REL:g} relative (absolute {DARK_REL:g} A I "
                "at zero), every key and polarization")
        if self.poynting is None:
            return Check("powers.poynting", True, "info", "not requested (--poynting)")
        data = _read_json(self.poynting, "the --poynting record", read_text=self.inputs.read_text)
        raw, _ = self._raw_powers(self.fresh)
        floor = DARK_REL * self._ai()
        seen, problems = read_poynting(data, self.keys, self.inputs.digest(self.source.root / "manifest.json"))
        for (ephi, k), f8b in sorted(seen.items()):
            if (ephi, k) not in raw:
                continue
            flux = raw[(ephi, k)][0]
            diff = abs(flux - f8b)
            where = _where(ephi, self.keys[k])
            self._note("poynting", _relative(flux, f8b) if diff > floor else 0.0, where, POYNTING_REL)
            if not diff <= max(POYNTING_REL * abs(f8b), floor):
                problems.append(f"{where}: the raw flux {flux!r} W against step 8b's flux_z_w {f8b!r} W (relative "
                                f"difference {_relative(flux, f8b):.3g})")
        return _row("powers.poynting", rule, problems, f"{len(seen)} records",
                    {"step_8b_status": data.get("status"), "step_8b_manifest_sha256": data.get("manifest_sha256")})

    # -- 7. convergence ----------------------------------------------------------------------------------------------
    @staticmethod
    def _differences(a: object, b: object) -> list[str]:
        a = a if isinstance(a, Mapping) else {}
        b = b if isinstance(b, Mapping) else {}
        return [f"{name} {a.get(name, 'missing')!r} vs {b.get(name, 'missing')!r}" for name in QUALIFICATION_FIELDS
                if not _same_value(a.get(name, _MISSING), b.get(name, _MISSING))]

    def _convergence(self) -> Check:
        src_m, fresh_m = self.source.manifest, self.fresh.manifest
        target = _number(_get(src_m, "solver", "max_delta_e", where="the source manifest"),
                         "the source manifest's solver.max_delta_e")
        if target <= 0.0:
            raise _Refused(f"the source manifest's solver.max_delta_e must be positive, got {target!r}")
        problems = []
        fresh_target = _get(fresh_m, "solver", "max_delta_e", where="the fresh manifest", default=None)
        if not _same_value(fresh_target, target, rel=0.0):
            problems.append(f"the fresh manifest's solver.max_delta_e {fresh_target!r} is not the source's {target!r}")
        source_recorded = _get(src_m, "solver", "convergence_qualification", where="", default=None)
        fresh_recorded = _get(fresh_m, "solver", "convergence_qualification", where="the fresh manifest")
        tables, source_q, fresh_q = {}, {}, {}
        for ephi in (0, 1):
            e = str(ephi)
            path = self.source.root / "logs" / f"convergence_Ephi{ephi}.txt"
            try:
                text = self.inputs.read_text(path)
            except (OSError, ValueError) as exc:
                problems.append(f"Ephi={ephi}: the source convergence table {path} is unreadable ({exc}): it is no "
                                "evidence of convergence")
                continue
            tables[e] = {"path": str(path), "sha256": self.inputs.recorded(path)}     # of the text qualified
            q = qualify(text, target)
            source_q[e] = {name: q[name] for name in QUALIFICATION_FIELDS}
            if not q["qualified"]:
                problems.append(f"Ephi={ephi}: the source table does not qualify at target {target:g}: "
                                + "; ".join(q["reasons"]))
            if source_recorded is not None:
                record = source_recorded.get(e) if isinstance(source_recorded, Mapping) else None
                diff = self._differences(record, source_q[e])
                if diff:
                    problems.append(f"Ephi={ephi}: the source manifest's solver.convergence_qualification disagrees "
                                    f"with its table: {', '.join(diff)}")
            record = fresh_recorded.get(e) if isinstance(fresh_recorded, Mapping) else None
            diff = self._differences(source_q[e], record)
            if diff:
                problems.append(f"Ephi={ephi}: the source qualification recomputed from its table against the fresh "
                                f"manifest's: {', '.join(diff)}")
            fresh_path = self.fresh.root / "logs" / f"convergence_Ephi{ephi}.txt"
            try:
                fq = qualify(self.inputs.read_text(fresh_path), target)
            except (OSError, ValueError) as exc:
                problems.append(f"Ephi={ephi}: the fresh convergence table {fresh_path} is unreadable ({exc})")
                continue
            fresh_q[e] = {name: fq[name] for name in QUALIFICATION_FIELDS}
            diff = self._differences(fresh_q[e], record)
            if diff:
                problems.append(f"Ephi={ephi}: the fresh table recomputed against the fresh manifest's record: "
                                f"{', '.join(diff)}")
        recorded = "the source manifest's record" if source_recorded is not None else "(the source manifest records none)"
        return _row("convergence", f"the source tables re-qualified at its target {target:g} (CDX-025): both "
                    "polarizations qualify and agree field by field with the fresh qualification", problems,
                    f"both qualify; agree with the fresh tables and record, and with {recorded}",
                    {"target": target, "source_tables": tables, "source_recomputed": source_q,
                     "fresh_recomputed": fresh_q, "source_manifest_has_qualification": source_recorded is not None})


# --- step 8b's poynting.json: one parser for the preflight and the powers.poynting row ------------------------------

def read_poynting(data: object, keys: Sequence[tuple[float, float]], manifest_sha256: str
                  ) -> tuple[dict[tuple[int, int], float], list[str]]:
    """The exit ``flux_z_w`` of every (Ephi, key index) in step 8b's record (the archived ``diagnose_poynting.py``'s
    ``poynting.json``), and what is wrong with the record, each problem named: made on another job than the one whose
    manifest hashes to ``manifest_sha256``; a record unreadable, off ``keys`` or repeated; a polarization absent; the
    declared keys a polarization lacks. ``keys`` are the declared (phi, theta) keys in degrees."""
    if not isinstance(data, Mapping):
        return {}, [f"the step-8b record must be a JSON object, got {type(data).__name__}"]
    problems: list[str] = []
    if data.get("manifest_sha256") != manifest_sha256:
        problems.append(f"the step-8b record was made on a job whose manifest_sha256 is "
                        f"{data.get('manifest_sha256')!r}, not this source's {manifest_sha256}")
    records = data.get("keys")
    if not isinstance(records, list):
        return {}, problems + [f"the step-8b record's keys must be a list, got {type(records).__name__}"]
    seen: dict[tuple[int, int], float] = {}
    for i, record in enumerate(records):
        at = f"the step-8b record keys[{i}]"
        try:
            ephi = _integer(_get(record, "ephi", where=at), f"{at}.ephi")
            phi, theta = _phi_theta(record, at)
            f8b = _number(_get(record, "exit", "flux_z_w", where=at), f"{at} ({_where(ephi, (phi, theta))}) "
                          "exit.flux_z_w")
        except _Refused as exc:
            problems.append(str(exc))
            continue
        k = dataset_v2.key_position(keys, phi, theta)
        if ephi not in (0, 1) or k is None:
            problems.append(f"{at}: Ephi={ephi} at {key_text((phi, theta))} is not a declared record")
        elif (ephi, k) in seen:
            problems.append(f"{at}: a second record of {_where(ephi, keys[k])}")
        else:
            seen[(ephi, k)] = f8b
    for ephi in (0, 1):
        missing = [k for k in range(len(keys)) if (ephi, k) not in seen]
        if missing and len(missing) == len(keys):
            problems.append(f"the step-8b record has no Ephi={ephi} records: polarization Ephi={ephi} is missing")
        elif missing:
            problems.append(f"the step-8b record lacks {len(missing)} Ephi={ephi} record(s), the first "
                            f"{_where(ephi, keys[missing[0]])}")
    return seen, problems


def poynting_problems(source_job: Path, poynting: Path) -> list[str]:
    """Before a re-export (``--preflight``): what keeps ``poynting`` from serving as the --poynting record of
    ``source_job``; empty when it can. The keys are the source manifest's excitation lists, the parser is the
    ``powers.poynting`` row's (``read_poynting``). Nothing is written."""
    source_job, poynting = Path(source_job), Path(poynting)
    manifest_path = source_job / "manifest.json"
    if not source_job.is_dir():
        return [f"the source job directory {source_job} does not exist"]
    if not manifest_path.is_file():
        return [f"no manifest.json in the source job {source_job}"]
    if not poynting.is_file():
        return [f"the --poynting file {poynting} does not exist"]
    try:
        phis, thetas = _Acceptance._declared_axes(_read_json(manifest_path, "the source manifest"),
                                                  "the source manifest")
        data = _read_json(poynting, "the --poynting record")
    except _Refused as exc:
        return [str(exc)]
    _, problems = read_poynting(data, [(p, t) for p in phis for t in thetas], sha256_file(manifest_path))
    return problems


# --- entry points ----------------------------------------------------------------------------------------------------

def write_report(result: ReexportResult) -> None:
    """Write ``result.to_dict()`` to ``result.report_target`` (nothing when it is None). An OSError is recorded in
    ``result.report_error``, which fails the run, and never raised."""
    if result.report_target is None:
        return
    try:
        write_json(Path(result.report_target), result.to_dict())
    except OSError as exc:
        result.report_error = f"{result.report_target} could not be written ({exc}); the run fails"
        return
    result.report = result.report_target


def check(source_job: Path, fresh_job: Path, poynting: Path | None = None, eps: float = EPS,
          write: bool = True) -> ReexportResult:
    """Run the acceptance of ``fresh_job`` (schema 3.0) against ``source_job`` (schema 1.0 or 3.0) and, with
    ``write``, write ``<fresh_job>/reexport_check.json`` (``write_report``); only into a fresh job whose sidecar
    declares schema 3.x and carries no conversion mark, so that a swapped call never writes into a schema-1 source and
    nothing is written into a converted dataset (OR-062). ``poynting`` is step 8b's poynting.json for the source job,
    or None.

    Raises ``FileNotFoundError`` when a job directory or the poynting file is missing (a usage error); every
    problem with the jobs' contents becomes a failing row instead.
    """
    source_job, fresh_job = Path(source_job), Path(fresh_job)
    for label, path in (("source", source_job), ("fresh", fresh_job)):
        if not path.is_dir():
            raise FileNotFoundError(f"the {label} job directory {path} does not exist")
    if poynting is not None and not Path(poynting).is_file():
        raise FileNotFoundError(f"the --poynting file {poynting} does not exist")
    if not (isinstance(eps, (int, float)) and math.isfinite(eps) and eps > 0.0):
        raise ValueError(f"eps must be a finite positive number, got {eps!r}")
    acceptance = _Acceptance(source_job, fresh_job, None if poynting is None else Path(poynting), float(eps))
    checks = acceptance.run()
    target = fresh_job / REPORT_NAME if acceptance.fresh_reportable else None
    result = ReexportResult(str(source_job), str(fresh_job), None if poynting is None else str(poynting), checks,
                            acceptance.largest, tolerances(float(eps)),
                            report_target=None if target is None else str(target),
                            binding=acceptance_gate.binding_block("reexport_check", fresh_job, source_job,
                                                                  acceptance.inputs.hashes))
    if write:
        write_report(result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bbsim.reexport_check", description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, required=True, help="the schema-1.0 or 3.0 source job directory")
    parser.add_argument("--fresh", type=Path, default=None,
                        help="the schema-3.0 job run_frequency --from-solved made from it (required unless "
                             "--preflight)")
    parser.add_argument("--poynting", type=Path, default=None,
                        help="step 8b's diagnose_poynting/poynting.json of the source job")
    parser.add_argument("--preflight", action="store_true",
                        help="before the re-export: check only that --poynting exists, was made on --source and "
                             "covers every key and both polarizations of it; exit 0, or 2 with the problems listed")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:             # argparse has printed its message
        return 2 if exc.code else 0
    if args.preflight:
        if args.poynting is None or args.fresh is not None:
            print("reexport_check: --preflight takes --source and --poynting, and no --fresh", file=sys.stderr)
            return 2
        problems = poynting_problems(args.source, args.poynting)
        for problem in problems:
            print(f"preflight: {problem}")
        if problems:
            print(f"PREFLIGHT: FAIL {len(problems)}")
            return 2
        print(f"PREFLIGHT: PASS {args.poynting} was made on {args.source} and covers every key and both polarizations")
        return 0
    if args.fresh is None:
        print("reexport_check: --fresh is required unless --preflight is given", file=sys.stderr)
        return 2
    try:
        result = check(args.source, args.fresh, args.poynting, write=False)
    except FileNotFoundError as exc:
        print(f"reexport_check: {exc}", file=sys.stderr)
        return 2
    print(result.format_rows(), flush=True)     # the table reaches the log before the report is written
    write_report(result)
    print(result.format_footer())
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
