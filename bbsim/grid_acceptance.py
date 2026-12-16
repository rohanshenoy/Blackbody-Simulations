"""Key-by-key acceptance of a 35-key solve against the 15-key solve of the same geometry (OR-036, HPC step 10b).

Usage::

    python -m bbsim.grid_acceptance --new JOB --reference JOB [--t-rel-tol 0.005]

``--new`` is a finished 3.0 job on OR-036's incidence grid (theta 90 to 180 deg in 15 deg steps, phi 0 to 90 deg
in 22.5 deg steps, both in the crack-local frame: 35 keys); ``--reference`` is the schema-1 job of the same dataset and
frequency on the 15-key grid (theta 0 to 180 deg and phi 0 to 90 deg in 45 deg steps): crack1 and crack2
``job_tight1`` (step 5d), the round gap ``job_reference1`` (step 8). The two grids share nine keys, ``SHARED_KEYS``,
phi {0, 45, 90} x theta {90, 135, 180} deg; this checks that the new solve reproduces the old one there, so that its
26 new keys can be trusted.

The compared quantity is the magnitude-power ratio T = OutgoingPower / IngoingPower on both sides, each from its
table's first row at the key: in 3.0 OutgoingPower is the integral of |Re S| over the exit face, exactly 0 on a dark
key, as schema 1 defines it (OR-062). The new table's powers are first held to its sidecar's records
(``dataset_v2.records``, matched by key value, not by position) at every key. The exit flux the sidecar records beside
them never enters: it differs from |Re S| by 0.2 % at normal incidence and 10 to 18 % on oblique keys (step 8b,
CDX-009), so it would hide the mesh and solver differences this measures. The tolerance, 0.5 % of T_ref, sits above
the mesh noise measured at MaxDeltaE 0.005 (0.1 % between separately meshed polarizations in step 5d, 0.3 % for the
round gap's 2.5 deg facet check in step 8).

Rows, in order (the first stops the rest when it fails, as nothing else can be read in the right way):

1. schema.declared: each job holds exactly one ``*.dataset.json`` sidecar; the new one declares schema 3.x, the
   reference 1.x, and neither carries a conversion mark (``provenance.converted_from``: a dataset converted from 2.0
   is not a job the runner wrote, OR-062). A 2.x declaration on either side is refused naming the converter
   (``dataset_v2.CONVERT_COMMAND``): no checker reads 2.x. The mark is checked first, so a converted dataset is
   refused as such whatever else it lacks.
2. identity: the same dataset_id and frequency_label on both.
3. grid.new: the new sidecar declares exactly OR-036's product grid, 5 phi x 7 theta = 35 keys.
4. grid.reference: the reference sidecar declares every shared key.
5. tables: both polarizations' ``waveguide.csv`` of both jobs readable, the new job's header exactly 3.0's 15 labels
   (the 16 of 2.0 refused naming the converter), the reference's leading columns Freq, Ephi, IWavePhi, IWaveTheta,
   OutgoingPower, IngoingPower (the same in both schemas, read by position), every key angle finite.
6. tables.keys: every table's rows lie at exactly one key of its own sidecar's declared product grid, every declared
   key has rows, every key the same number, and that number is the same in both polarizations of a job (CDX-040: the
   nine shared keys alone must not certify a table that lacks the other 26).
7. tables.identity: every row's Freq is its sidecar's frequency_label and its Ephi the directory's polarization
   (CDX-040). BBRsim reads the polarization from the directory name, never this column; the row checks only that
   the producer's record is consistent. Rows 6 and 7 read ``waveguide.csv`` only: BBRsim checks ``far_field.csv``'s
   keys, Freq and rows per key at load (BBR007, BBR009, BBR012).
8. powers.ingoing: IngoingPower finite, positive and constant within each table, and equal between the new and the
   reference tables, to 1e-9 relative (same geometry, same Ei: the key's constant A I).
9. transmittance.shared_keys: first the new sidecar's records read (``dataset_v2.records``) and, at every declared
   key with rows, the new table's OutgoingPower held to them: on a lit key finite, the same on every row and equal to
   the record's t x IngoingPower (finite and positive) to 1e-12 relative; on a dark key exactly 0 on every row (OR-038,
   OR-062). Then, per shared key and polarization, where T_ref >= 1e-3 x the polarization's largest
   T_ref over the shared keys, |T_new - T_ref| <= t_rel_tol x T_ref; keys below that band are reported as noise and
   do not fail (crack1's E-along-slot polarization at normal incidence carries T about 1e-10); a noise row whose
   T_new lies inside the band carries a note saying so.
10. fields.pointwise.inputs (CDX-026, S42; severity fail): both jobs' datasets read for ``bbsim.field_pairing``,
    validated in their own schema over every declared key, the 3.0 fields as stored, and aligned at the nine shared
    keys: exit points equal to 1e-12 m and far-field angles to 1e-9 deg in row order, the schema-1 grid's derived
    step equal to the 3.0 declaration, no transmitting basis with a zero norm (BBR027).
11. fields.pointwise (CDX-026, S42): the common-normalized densities g0, g1 and h of the two solves compared point by
    point at the shared keys, for the exit field and the far field, each deviation scaled to its reference maximum
    (``field_pairing``). A relative sign or phase between the polarizations, invisible to every integrated quantity
    where the overlap integrates to zero, moves h. Enforced (HF-055, HF-056): severity fail, each deviation judged
    against its field's tolerance, exit 0.1 and far field 0.02, set from the October jobs' measuring run. Under a
    measuring policy the row is severity info with the verdict "not judged". The policy (``field_pairing.policy()``)
    is part of ``tolerances()``, so a report made under another policy is refused at assembly.
12. binding.inputs (CDX-038): every file the rows read was read through one ``acceptance_gate.InputCapture``, so each
    was hashed as it was parsed; at the end every core file of both jobs (``acceptance_gate.job_files``) is hashed
    again, the manifests only for their hash, and any file whose bytes changed fails the row. The report's
    ``binding`` holds those digests, which assembly checks against the files before copying them.

Every number read must be finite: a missing, malformed or non-finite value fails the row that reads it, naming the key
and polarization where there is one, and never escapes as an exception (CDX-030: nothing is compared with NaN). The
rows, the per-key table, the binding and the verdict go to ``<new>/grid_acceptance.json`` (written only into a job
whose sidecar declares schema 3 and carries no conversion mark, never into a 15-key source job or a converted dataset),
after the table is printed; a report that cannot be written is named on its own ``report:`` line and fails the run,
without a traceback. The printed table ends in ``GRID35: PASS`` or ``GRID35: FAIL <n>`` (n failing rows). Exit code 0
on PASS, 1 on FAIL, 2 when a job directory is missing or the arguments are wrong.
"""
from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bbsim import acceptance_gate, dataset_v2, field_pairing, schema
from bbsim.acceptance_rows import RowVerdicts, guard
from bbsim.acceptance_rows import Refused as _Refused
from bbsim.acceptance_rows import at_key as _where
from bbsim.acceptance_rows import get as _get
from bbsim.acceptance_rows import number as _number
from bbsim.acceptance_rows import read_json as _read_json
from bbsim.acceptance_rows import row as _row
from bbsim.compare import POWER_REL, Check
from bbsim.dataset_v2 import CONVERT_COMMAND, key_text
from bbsim.manifest import write_json
from bbsim.naming import dataset_dir_name

REPORT_NAME = "grid_acceptance.json"
# The nine keys both grids declare: phi in {0, 45, 90} and theta in {90, 135, 180} deg, all reachable.
SHARED_KEYS = [(p, t) for p in (0.0, 45.0, 90.0) for t in (90.0, 135.0, 180.0)]
T_REL_TOL = 0.005          # |T_new - T_ref| <= T_REL_TOL * T_ref on the compared keys
NOISE_REL = 1e-3           # a key whose T_ref is below NOISE_REL * the polarization's largest T_ref is noise
INGOING_REL = 1e-9         # IngoingPower within a table and between the jobs
GRID_PHI_DEG = (0.0, 22.5, 45.0, 67.5, 90.0)                              # OR-036
GRID_THETA_DEG = (90.0, 105.0, 120.0, 135.0, 150.0, 165.0, 180.0)        # OR-036
KEY_DEG = dataset_v2.KEY_TOL_DEG
NEW_MAJOR, REFERENCE_MAJOR = "3", "1"
INTERIM_MAJOR = "2"        # read by no checker: converted to 3.0 first (OR-062)
# The new job's 3.0 header, and the 2.0 one refused naming the converter.
NEW_COLUMNS = list(dataset_v2.WAVEGUIDE_COLUMNS_V3)
INTERIM_COLUMNS = list(schema.WAVEGUIDE_COLUMNS_V2)
# The waveguide table's first six columns, the same labels and positions in schema 1.0 and 3.0.
LEADING_COLUMNS = ["Freq", "Ephi", "IWavePhi", "IWaveTheta", "OutgoingPower", "IngoingPower"]
FREQ, EPHI, PHI, THETA, OUTGOING, INGOING = 0, 1, 2, 3, 4, 5


def tolerances(t_rel_tol: float = T_REL_TOL) -> dict[str, object]:
    """The tolerances a report records, and assembly expects (``acceptance_gate.expected_tolerances``): the power
    tolerances and the pointwise comparison's policy (CDX-026, S42)."""
    return {"t_rel_tol": t_rel_tol, "noise_rel": NOISE_REL, "ingoing_rel": INGOING_REL, "key_deg": KEY_DEG,
            **field_pairing.policy()}


def required_rows() -> dict[str, str]:
    """The pointwise rows a grid report must hold, by name, at their severity under the current policy (assembly's
    ``acceptance_gate.expected_rows``)."""
    return {"fields.pointwise.inputs": "fail", "fields.pointwise": field_pairing.metric_severity()}


# --- small helpers ---------------------------------------------------------------------------------------------------

def _axis(sidecar: Mapping, name: str, where: str) -> list[float]:
    values = _get(sidecar, "excitation", name, where=where)
    if not isinstance(values, list) or not values:
        raise _Refused(f"{where}'s excitation.{name} must be a non-empty list, got {values!r}")
    numbers = [_number(v, f"{where}'s excitation.{name}") for v in values]
    ordered = sorted(numbers)
    if any(b - a <= KEY_DEG for a, b in zip(ordered, ordered[1:])):
        raise _Refused(f"{where}'s excitation.{name} repeats a value: {numbers}")
    return ordered


def _same_axis(declared: Sequence[float], expected: Sequence[float]) -> bool:
    return len(declared) == len(expected) and all(abs(a - b) <= KEY_DEG for a, b in zip(declared, expected))


def _holds(axis: Sequence[float], value: float) -> bool:
    return any(abs(a - value) <= KEY_DEG for a in axis)


def _finite_or_none(value: float | None) -> float | None:
    return float(value) if value is not None and math.isfinite(value) else None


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


# --- the result ------------------------------------------------------------------------------------------------------

@dataclass
class GridResult(RowVerdicts):
    """The rows in order, one comparison record per shared key and polarization (``phi_deg``, ``theta_deg``,
    ``ephi``, ``t_new``, ``t_ref``, ``rel_diff`` = (T_new - T_ref) / T_ref, ``status`` PASS, FAIL or noise, ``note``),
    the tolerance used, where the JSON report goes and whether it was written, and the verdict. A report that could
    not be written fails the run."""

    new_job: str
    reference_job: str
    t_rel_tol: float
    checks: list[Check]
    rows: list[dict[str, Any]] = field(default_factory=list)
    report_target: str | None = None   # <new>/grid_acceptance.json for a declared, unconverted 3.0 job, else None
    report: str | None = None          # the JSON written (``write_report``)
    report_error: str | None = None    # why it could not be written
    binding: dict | None = None        # acceptance_gate.binding_block over the bytes the rows read (CDX-038)

    @property
    def passed(self) -> bool:
        return super().passed and self.report_error is None

    @property
    def verdict(self) -> str:
        if self.passed:
            return "GRID35: PASS"
        return f"GRID35: FAIL {len(self.failures) + (1 if self.report_error else 0)}"

    def to_dict(self) -> dict[str, Any]:
        return {"new_job": self.new_job, "reference_job": self.reference_job, "passed": self.passed,
                "failed": len(self.failures), "verdict": self.verdict,
                "tolerances": tolerances(self.t_rel_tol), "shared_keys": [list(k) for k in SHARED_KEYS],
                "checks": [asdict(c) for c in self.checks], "rows": [dict(r) for r in self.rows],
                "binding": self.binding}

    def format_table(self) -> str:
        return self.format_rows() + "\n" + self.format_footer()

    def format_footer(self) -> str:
        """The report line and the verdict: what ``main`` prints after writing the report."""
        if self.report:
            report = f"report: {self.report}"
        elif self.report_error:
            report = f"report: {self.report_error}"
        else:
            report = ("report: not written (the new job is not a declared schema-3 job the runner wrote; a 15-key "
                      "source or a converted dataset is never written)")
        return "\n".join(["", report, "", self.verdict])

    def format_rows(self) -> str:
        """The header, the check rows and the per-key table: what ``main`` prints before writing the report."""
        policy = field_pairing.policy()
        lines = [f"new:       {self.new_job}", f"reference: {self.reference_job}",
                 f"tolerances: t_rel_tol={self.t_rel_tol:g} noise_rel={NOISE_REL:g} ingoing_rel={INGOING_REL:g}",
                 f"pointwise: fields_pointwise_policy={policy['fields_pointwise_policy']} "
                 f"mode={policy['fields_pointwise_mode']} "
                 f"tol={field_pairing.tol_text(policy['fields_pointwise_tol'])}", ""]
        for c in self.checks:
            status = ("PASS" if c.passed else "FAIL") if c.severity == "fail" else ("INFO" if c.passed else "SKIP")
            if c.values.get("verdict") == "not judged":          # the pointwise row: skipped, not agreed (S42)
                status = "SKIP"
            lines.append(f"{status:4} {c.name:25} {c.detail}")
        if self.rows:
            lines += ["", f"{'phi':>6} {'theta':>6} {'Ephi':>4} {'T_new':>16} {'T_ref':>16} {'rel_diff':>10}  status"]
            for r in self.rows:
                t_new = "-" if r["t_new"] is None else f"{r['t_new']:.10g}"
                t_ref = "-" if r["t_ref"] is None else f"{r['t_ref']:.10g}"
                rel = "-" if r["rel_diff"] is None else f"{r['rel_diff']:+.4%}"
                note = f"  ({r['note']})" if r.get("note") else ""
                lines.append(f"{r['phi_deg']:>6g} {r['theta_deg']:>6g} {r['ephi']:>4d} {t_new:>16} {t_ref:>16} "
                             f"{rel:>10}  {r['status']}{note}")
        return "\n".join(lines)


# --- the acceptance --------------------------------------------------------------------------------------------------

@dataclass
class _Job:
    label: str
    root: Path
    sidecar: dict = field(default_factory=dict)
    # Per Ephi, the columns this acceptance reads: Freq as strings ("freq"), and as floats Ephi, phi, theta,
    # OutgoingPower ("out") and IngoingPower ("in").
    tables: dict[int, dict[str, np.ndarray]] = field(default_factory=dict)

    def waveguide(self, ephi: int) -> Path:
        where = f"the {self.label} sidecar"
        dataset_id = _get(self.sidecar, "dataset_id", where=where)
        if not isinstance(dataset_id, str) or not dataset_id:
            raise _Refused(f"{where}'s dataset_id must be a non-empty string, got {dataset_id!r}")
        frequency = _number(_get(self.sidecar, "frequency_ghz", where=where), f"{where}'s frequency_ghz")
        return self.root / dataset_dir_name(dataset_id, frequency, ephi) / "waveguide.csv"


class _Acceptance:
    def __init__(self, new: Path, reference: Path, t_rel_tol: float):
        self.new, self.reference = _Job("new", new), _Job("reference", reference)
        self.tol = t_rel_tol
        self.rows: list[dict[str, Any]] = []
        self.inputs = acceptance_gate.InputCapture()     # every job file is read through it (CDX-038)
        self.new_reportable = False      # the new sidecar declares 3.x and carries no conversion mark (schema.declared)

    @staticmethod
    def _guard(name: str, step: Any) -> Check:
        return guard([name], lambda: [step()])[0]     # a refusal is a failing row, never a traceback (CDX-030)

    def run(self) -> list[Check]:
        checks = [self._guard("schema.declared", self._schemas)]
        if not checks[0].passed:
            return checks
        for name, step in (("identity", self._identity), ("grid.new", self._grid_new),
                           ("grid.reference", self._grid_reference), ("tables", self._tables),
                           ("tables.keys", self._table_keys), ("tables.identity", self._table_identity),
                           ("powers.ingoing", self._ingoing), ("transmittance.shared_keys", self._transmittance)):
            checks.append(self._guard(name, step))
        checks += guard(["fields.pointwise.inputs", "fields.pointwise"], self._pointwise)
        checks.append(self._guard("binding.inputs", self._binding_inputs))
        return checks

    # -- 10, 11. the pointwise pair comparison (CDX-026, S42) -------------------------------------------------------
    def _pointwise(self) -> list[Check]:
        result = field_pairing.compare_jobs(self.new.root, self.reference.root, self.inputs, SHARED_KEYS)
        return field_pairing.checks("fields", result)

    # -- 12. the bytes judged (CDX-038) ---------------------------------------------------------------------------
    def _binding_inputs(self) -> Check:
        problems: list[str] = []
        files = acceptance_gate.evidence_files("grid_acceptance", self.new.root, self.reference.root, self.new.sidecar)
        for path in files:
            try:
                self.inputs.digest(path)
            except OSError as exc:
                problems.append(f"{path} is unreadable ({exc})")
            except acceptance_gate.InputChanged:
                pass                                     # in self.inputs.problems
        problems = list(dict.fromkeys(self.inputs.problems + problems))
        return _row("binding.inputs", "every file read once and unchanged until the end of the check, every core file "
                    "of both jobs hashed", problems, f"{len(self.inputs.hashes)} files bound")

    # -- 1. declared schemas -------------------------------------------------------------------------------------
    def _schemas(self) -> Check:
        problems: list[str] = []
        declared: dict[str, object] = {}
        for job, major in ((self.new, NEW_MAJOR), (self.reference, REFERENCE_MAJOR)):
            sidecars = sorted(job.root.glob("*.dataset.json"))
            if len(sidecars) != 1:
                names = f": {[p.name for p in sidecars]}" if sidecars else ""
                problems.append(f"the {job.label} job holds {len(sidecars)} dataset sidecars (*.dataset.json), "
                                f"not 1{names}")
                continue
            try:
                job.sidecar = _read_json(sidecars[0], f"the {job.label} sidecar", read_text=self.inputs.read_text)
            except _Refused as exc:
                problems.append(str(exc))
                continue
            version = job.sidecar.get("schema_version")
            declared[job.label] = version
            at = f"the {job.label} sidecar {sidecars[0].name}"
            mark = _conversion_mark(job.sidecar)          # first: a converted dataset is refused as such (OR-062)
            if mark is not None:
                problems.append(f"{at} {mark}: a converted dataset is not a job the runner wrote, and is never "
                                f"accepted as the {job.label} job")
            elif _major(version) == INTERIM_MAJOR:
                problems.append(f"{at} declares schema_version {version!r}, the interim 2.x format, which no checker "
                                f"reads; the {job.label} job must be schema {major}.x, and a 2.x dataset is converted "
                                f"to 3.0 first with {CONVERT_COMMAND}")
            elif _major(version) != major:
                problems.append(f"{at} declares schema_version {version!r}; the {job.label} job must be schema "
                                f"{major}.x")
            elif job is self.new:
                self.new_reportable = True
        return _row("schema.declared", f"the new job declares schema {NEW_MAJOR}.x, the reference schema "
                    f"{REFERENCE_MAJOR}.x, each in its one sidecar and neither converted from 2.0", problems,
                    f"new {declared.get('new')!r}, reference {declared.get('reference')!r}", {"declared": declared})

    # -- 2. identity ---------------------------------------------------------------------------------------------
    def _identity(self) -> Check:
        problems = []
        for name in ("dataset_id", "frequency_label"):
            a, b = self.new.sidecar.get(name), self.reference.sidecar.get(name)
            if not isinstance(a, str) or not a or a != b:
                problems.append(f"{name}: new {a!r}, reference {b!r}")
        return _row("identity", "the same dataset_id and frequency_label on both", problems,
                    f"{self.new.sidecar.get('dataset_id')} at {self.new.sidecar.get('frequency_label')}")

    # -- 3, 4. declared grids ------------------------------------------------------------------------------------
    def _grid_new(self) -> Check:
        where = "the new sidecar"
        phis, thetas = _axis(self.new.sidecar, "incident_phi_deg", where), _axis(self.new.sidecar,
                                                                                  "incident_theta_deg", where)
        problems = []
        if not (_same_axis(phis, GRID_PHI_DEG) and _same_axis(thetas, GRID_THETA_DEG)):
            problems.append(f"the new job declares {len(phis)} x {len(thetas)} = {len(phis) * len(thetas)} keys, phi "
                            f"{phis} x theta {thetas} deg, not OR-036's 35")
        return _row("grid.new", f"the new job declares OR-036's 35-key grid, phi {list(GRID_PHI_DEG)} x theta "
                    f"{list(GRID_THETA_DEG)} deg", problems, f"{len(phis) * len(thetas)} keys")

    def _grid_reference(self) -> Check:
        where = "the reference sidecar"
        phis = _axis(self.reference.sidecar, "incident_phi_deg", where)
        thetas = _axis(self.reference.sidecar, "incident_theta_deg", where)
        problems = [f"the reference does not declare {key_text(key)}" for key in SHARED_KEYS
                    if not (_holds(phis, key[0]) and _holds(thetas, key[1]))]
        return _row("grid.reference", "the reference job declares all nine shared keys", problems,
                    f"{len(phis) * len(thetas)} keys declared, the nine shared among them")

    # -- 5. tables -----------------------------------------------------------------------------------------------
    def _tables(self) -> Check:
        problems = []
        columns = {"ephi": EPHI, "phi": PHI, "theta": THETA, "out": OUTGOING, "in": INGOING}
        for job in (self.new, self.reference):
            header = NEW_COLUMNS if job is self.new else None
            for ephi in (0, 1):
                at = f"the {job.label} Ephi={ephi} waveguide.csv"
                try:
                    path = job.waveguide(ephi)
                    raw = self.inputs.parse(path, lambda f, at=at, path=path, header=header: self._read_table(
                        f, at, path, columns, header))
                except _Refused as exc:
                    problems.append(str(exc))
                    continue
                except (OSError, ValueError) as exc:
                    problems.append(f"{at} is unreadable: {exc}")
                    continue
                read = [FREQ, *sorted(columns.values())]
                values = {name: pd.to_numeric(raw.iloc[:, read.index(pos)], errors="coerce").to_numpy(dtype=float)
                          for name, pos in columns.items()}
                bad = ~(np.isfinite(values["phi"]) & np.isfinite(values["theta"]))
                if bad.any():
                    problems.append(f"{at}: {int(bad.sum())} rows with a non-finite IWavePhi or IWaveTheta, the "
                                    f"first at row {int(np.flatnonzero(bad)[0])}")
                    continue
                if not len(values["phi"]):
                    problems.append(f"{at} has no rows")
                    continue
                values["freq"] = np.asarray(raw[LEADING_COLUMNS[FREQ]].tolist(), dtype=object)
                job.tables[ephi] = values
        summary = "" if problems else "; ".join(
            f"{job.label} {len(job.tables[0]['phi'])} / {len(job.tables[1]['phi'])} rows (Ephi=0 / 1)"
            for job in (self.new, self.reference))
        return _row("tables", "both polarizations' waveguide.csv of both jobs readable, the new job's header the 3.0 "
                    f"columns, leading columns {LEADING_COLUMNS}, every key angle finite", problems, summary)

    @staticmethod
    def _read_table(f: Any, at: str, path: Path, columns: Mapping[str, int],
                    expected: Sequence[str] | None) -> pd.DataFrame:
        """The header checked (the whole of it against ``expected`` when given), then the columns read, from the one
        captured copy of the file's bytes."""
        header = list(pd.read_csv(f, nrows=0).columns)
        if expected is not None and header != list(expected):
            if header == INTERIM_COLUMNS:
                raise _Refused(f"{at} ({path}) carries the 16 columns of 2.0, ending in {INTERIM_COLUMNS[-1]}: the "
                               f"interim 2.x format is read by no checker; convert the dataset to 3.0 first with "
                               f"{CONVERT_COMMAND}")
            raise _Refused(f"{at} ({path}) carries {header}, not the 3.0 columns {list(expected)}")
        if header[:len(LEADING_COLUMNS)] != LEADING_COLUMNS:
            raise _Refused(f"{at} ({path}) begins {header[:len(LEADING_COLUMNS)]}, not {LEADING_COLUMNS}")
        f.seek(0)
        return pd.read_csv(f, usecols=[FREQ, *sorted(columns.values())], header=0, dtype={LEADING_COLUMNS[FREQ]: str},
                           keep_default_na=False)

    def _key_rows(self, job: _Job, ephi: int, key: tuple[float, float]) -> np.ndarray:
        table = job.tables[ephi]
        return np.flatnonzero((np.abs(table["phi"] - key[0]) <= KEY_DEG) & (np.abs(table["theta"] - key[1]) <= KEY_DEG))

    # -- 6, 7. the tables' actual keys and identity (CDX-040) ----------------------------------------------------------
    def _declared_keys(self, job: _Job) -> list[tuple[float, float]]:
        where = f"the {job.label} sidecar"
        phis = _axis(job.sidecar, "incident_phi_deg", where)
        thetas = _axis(job.sidecar, "incident_theta_deg", where)
        return [(p, t) for p in phis for t in thetas]

    def _table_keys(self) -> Check:
        problems: list[str] = []
        summary: list[str] = []
        for job in (self.new, self.reference):
            keys = self._declared_keys(job)
            per_key_rows: dict[int, int] = {}
            for ephi in (0, 1):
                at = f"the {job.label} Ephi={ephi} table"
                if ephi not in job.tables:
                    problems.append(f"{at} is not usable (tables)")
                    continue
                table = job.tables[ephi]
                index = dataset_v2.key_index(table["phi"], table["theta"], keys)
                off = np.flatnonzero(index < 0)
                if off.size:
                    i = int(off[0])
                    problems.append(f"{at}: {off.size} rows at no single declared key, the first at "
                                    f"{key_text((float(table['phi'][i]), float(table['theta'][i])))}")
                    continue
                counts = np.bincount(index, minlength=len(keys))
                missing = np.flatnonzero(counts == 0)
                if missing.size:
                    problems.append(f"{at}: {missing.size} declared keys have no rows, the first "
                                    f"{key_text(keys[int(missing[0])])}")
                    continue
                uneven = np.flatnonzero(counts != counts[0])
                if uneven.size:
                    k = int(uneven[0])
                    problems.append(f"{at}: {int(counts[k])} rows at {key_text(keys[k])} against {int(counts[0])} at "
                                    f"{key_text(keys[0])}: not the same rows per key")
                    continue
                per_key_rows[ephi] = int(counts[0])
            if len(per_key_rows) == 2:
                if per_key_rows[0] != per_key_rows[1]:
                    problems.append(f"the {job.label} job: {per_key_rows[0]} rows per key in Ephi=0 against "
                                    f"{per_key_rows[1]} in Ephi=1")
                else:
                    summary.append(f"{job.label} {len(keys)} keys x {per_key_rows[0]} rows")
        return _row("tables.keys", "every table's rows at exactly its sidecar's declared keys, every declared key with "
                    "rows, the same rows per key in both polarizations", problems,
                    ", ".join(summary) + ", both polarizations")

    def _table_identity(self) -> Check:
        problems: list[str] = []
        for job in (self.new, self.reference):
            label = job.sidecar.get("frequency_label")
            for ephi in (0, 1):
                at = f"the {job.label} Ephi={ephi} table"
                if ephi not in job.tables:
                    problems.append(f"{at} is not usable (tables)")
                    continue
                table = job.tables[ephi]
                wrong = np.flatnonzero(table["freq"] != label)
                if wrong.size:
                    i = int(wrong[0])
                    problems.append(f"{at}: Freq {table['freq'][i]!r} on {wrong.size} rows (the first at row {i}), not "
                                    f"the sidecar's frequency_label {label!r}")
                wrong = np.flatnonzero(~(table["ephi"] == ephi))
                if wrong.size:
                    i = int(wrong[0])
                    problems.append(f"{at}: Ephi {float(table['ephi'][i])!r} on {wrong.size} rows (the first at row "
                                    f"{i}), not the directory's {ephi}")
        return _row("tables.identity", "every row's Freq its sidecar's frequency_label and its Ephi the directory's "
                    "polarization (the producer's record; BBRsim reads the directory)", problems,
                    f"Freq {self.new.sidecar.get('frequency_label')} and Ephi 0 / 1 on every row of the four tables")

    # -- 8. IngoingPower ------------------------------------------------------------------------------------------
    def _ingoing(self) -> Check:
        problems = []
        constants: dict[tuple[str, int], float] = {}
        for job in (self.reference, self.new):
            for ephi in (0, 1):
                at = f"the {job.label} Ephi={ephi} table"
                if ephi not in job.tables:
                    problems.append(f"{at} is not usable (tables)")
                    continue
                table = job.tables[ephi]
                values = table["in"]
                bad = ~np.isfinite(values) | ~(values > 0.0)
                if bad.any():
                    i = int(np.flatnonzero(bad)[0])
                    key = (float(table["phi"][i]), float(table["theta"][i]))
                    problems.append(f"{at}: IngoingPower {float(values[i])!r} W at {key_text(key)} is not a finite "
                                    "positive number")
                    continue
                first = float(values[0])
                spread = np.abs(values - first) / first
                if not np.all(spread <= INGOING_REL):
                    i = int(np.argmax(spread))
                    key = (float(table["phi"][i]), float(table["theta"][i]))
                    problems.append(f"{at}: IngoingPower {float(values[i])!r} W at {key_text(key)} differs from its "
                                    f"first row's {first!r} W by {float(spread[i]):.3g} relative, beyond "
                                    f"{INGOING_REL:g}: not constant")
                    continue
                constants[(job.label, ephi)] = first
        if constants:
            base_label, base = next(iter(constants.items()))
            for (label, ephi), value in constants.items():
                rel = abs(value - base) / base
                if not rel <= INGOING_REL:
                    problems.append(f"the {label} Ephi={ephi} IngoingPower {value!r} W against the {base_label[0]} "
                                    f"Ephi={base_label[1]} {base!r} W: {rel:.3g} relative, beyond {INGOING_REL:g}")
        return _row("powers.ingoing", f"IngoingPower finite, positive and constant within each table and equal between "
                    f"the jobs, to {INGOING_REL:g} relative (the key's constant A I)", problems,
                    f"A I = {next(iter(constants.values()))!r} W in all four tables" if constants else "")

    # -- 9. the comparison ---------------------------------------------------------------------------------------
    def _new_records(self) -> dataset_v2.Records:
        """The new sidecar's records (``dataset_v2.records``: every declared key once, matched by value, its t and dark
        flag per polarization); a sidecar whose records cannot be read refuses the row."""
        try:
            return dataset_v2.records(self.new.sidecar, "the new sidecar")
        except dataset_v2.DatasetV2Error as exc:
            raise _Refused(str(exc)) from exc

    def _new_powers(self, records: dataset_v2.Records) -> dict[tuple[int, int], str]:
        """Per (record position, Ephi), why the new table's OutgoingPower at that key is not its record's (OR-038,
        OR-062): on a dark key any row not exactly 0; on a lit key a row whose OutgoingPower is not finite, whose
        IngoingPower is not finite and positive, whose OutgoingPower differs from the key's first row, or that is not
        the record's t x IngoingPower to ``POWER_REL``. Keys without rows and unusable tables are left to the rows
        that check them (tables, tables.keys)."""
        found: dict[tuple[int, int], str] = {}
        for ephi in (0, 1):
            table = self.new.tables.get(ephi)
            if table is None:
                continue
            index = dataset_v2.key_index(table["phi"], table["theta"], records.keys)
            for k, key in enumerate(records.keys):
                rows = np.flatnonzero(index == k)
                if not rows.size:
                    continue
                at = f"the new Ephi={ephi} table at {key_text(key)}"
                out, inn = table["out"][rows], table["in"][rows]
                if records.dark[ephi][k]:
                    nonzero = np.flatnonzero(~(out == 0.0))
                    if nonzero.size:
                        j = int(nonzero[0])
                        found[(k, ephi)] = (f"{at}: the record is dark but OutgoingPower is {float(out[j])!r} W on "
                                            f"data row {int(rows[j])} ({nonzero.size} of the key's {rows.size} rows), "
                                            "not exactly 0")
                    continue
                t = records.t[ephi][k]
                bad = np.flatnonzero(~np.isfinite(out))
                if bad.size:
                    j = int(bad[0])
                    found[(k, ephi)] = (f"{at}: OutgoingPower {float(out[j])!r} W on data row {int(rows[j])} is not "
                                        "finite")
                    continue
                bad = np.flatnonzero(~(np.isfinite(inn) & (inn > 0.0)))
                if bad.size:
                    j = int(bad[0])
                    found[(k, ephi)] = (f"{at}: IngoingPower {float(inn[j])!r} W on data row {int(rows[j])} is not a "
                                        "finite positive number")
                    continue
                varies = np.flatnonzero(out != out[0])
                if varies.size:
                    j = int(varies[0])
                    found[(k, ephi)] = (f"{at}: OutgoingPower varies within the key, {float(out[0])!r} W on data row "
                                        f"{int(rows[0])} and {float(out[j])!r} W on data row {int(rows[j])}")
                    continue
                expected = t * inn
                rel = np.abs(out - expected) / expected
                off = np.flatnonzero(~(rel <= POWER_REL))
                if off.size:
                    j = int(off[0])
                    found[(k, ephi)] = (f"{at}: OutgoingPower {float(out[j])!r} W on data row {int(rows[j])} is not "
                                        f"the sidecar's t * IngoingPower = {t!r} * {float(inn[j])!r} = "
                                        f"{float(expected[j])!r} W (relative difference {float(rel[j]):.3g}, limit "
                                        f"{POWER_REL:g})")
        return found

    def _t_ref(self, ephi: int, key: tuple[float, float]) -> float:
        job = self.reference
        if ephi not in job.tables:
            raise _Refused(f"the reference Ephi={ephi} table is not usable (tables)")
        rows = self._key_rows(job, ephi, key)
        if not rows.size:
            raise _Refused(f"the reference Ephi={ephi} table has no rows at {key_text(key)}")
        out, inn = job.tables[ephi]["out"][rows], job.tables[ephi]["in"][rows]
        if not np.all(np.isfinite(out)):
            raise _Refused(f"the reference OutgoingPower is not finite ({float(out[~np.isfinite(out)][0])!r} W)")
        if not (math.isfinite(inn[0]) and inn[0] > 0.0):
            raise _Refused(f"the reference IngoingPower {float(inn[0])!r} W is not a finite positive number")
        if out[0] < 0.0:
            raise _Refused(f"the reference OutgoingPower {float(out[0])!r} W is negative")
        return float(out[0]) / float(inn[0])

    def _t_new(self, ephi: int, key: tuple[float, float], records: dataset_v2.Records,
               powers: Mapping[tuple[int, int], str]) -> float:
        """OutgoingPower / IngoingPower from the new table's first row at ``key``, once its powers agree with the
        sidecar's record there (``_new_powers``): exactly 0 on a dark key."""
        k = dataset_v2.key_position(records.keys, *key)
        if k is None:
            raise _Refused(f"the new sidecar's transmittance.per_key has no record at {key_text(key)}")
        if (k, ephi) in powers:
            raise _Refused(powers[(k, ephi)])
        if ephi not in self.new.tables:
            raise _Refused(f"the new Ephi={ephi} table is not usable (tables)")
        rows = self._key_rows(self.new, ephi, key)
        if not rows.size:
            raise _Refused(f"the new Ephi={ephi} table has no rows at {key_text(key)}")
        table = self.new.tables[ephi]
        inn = float(table["in"][rows[0]])
        if not (math.isfinite(inn) and inn > 0.0):         # a dark key's IngoingPower is not checked above
            raise _Refused(f"the new IngoingPower {inn!r} W is not a finite positive number")
        return float(table["out"][rows[0]]) / inn

    def _transmittance(self) -> Check:
        records = self._new_records()
        powers = self._new_powers(records)
        shared = {k for k, key in enumerate(records.keys) if dataset_v2.key_position(SHARED_KEYS, *key) is not None}
        # A key the reference does not have is reported here; a shared key's problem goes on its comparison row.
        problems = [problem for (k, _), problem in sorted(powers.items()) if k not in shared]
        values: dict[tuple[int, int], tuple[float | None, float | None, str | None]] = {}
        for k, key in enumerate(SHARED_KEYS):
            for ephi in (0, 1):
                t_new = t_ref = None
                notes = []
                try:
                    t_ref = self._t_ref(ephi, key)
                except _Refused as exc:
                    notes.append(str(exc))
                try:
                    t_new = self._t_new(ephi, key, records, powers)
                except _Refused as exc:
                    notes.append(str(exc))
                values[(k, ephi)] = (t_new, t_ref, "; ".join(notes) or None)
        largest = {}
        for ephi in (0, 1):
            refs = [v[1] for (k, e), v in values.items() if e == ephi and v[1] is not None]
            largest[ephi] = max(refs) if refs and max(refs) > 0.0 else None
            if largest[ephi] is None:
                problems.append(f"Ephi={ephi}: no positive T_ref among the shared keys, so no key can be compared")
        failures: list[str] = list(problems)
        counts = {"PASS": 0, "FAIL": 0, "noise": 0}
        noted = 0
        self.rows = []
        for k, key in enumerate(SHARED_KEYS):
            for ephi in (0, 1):
                t_new, t_ref, note = values[(k, ephi)]
                rel = (t_new - t_ref) / t_ref if t_new is not None and t_ref is not None and t_ref != 0.0 else None
                if note is not None:
                    status = "FAIL"
                    failures.append(f"{_where(ephi, key)}: {note}")
                elif largest[ephi] is None:
                    status, note = "FAIL", "no positive T_ref for this polarization"
                elif t_ref >= NOISE_REL * largest[ephi]:
                    if abs(t_new - t_ref) <= self.tol * t_ref:
                        status = "PASS"
                    else:
                        status = "FAIL"
                        failures.append(f"{_where(ephi, key)}: T_new {t_new!r} against T_ref {t_ref!r}, "
                                        f"{rel:+.4%}, beyond {self.tol:g}")
                else:
                    status = "noise"
                    if t_new >= NOISE_REL * largest[ephi]:
                        noted += 1
                        note = (f"T_new {t_new:.6g} is above the noise band ({NOISE_REL:g} x the largest T_ref = "
                                f"{NOISE_REL * largest[ephi]:.6g}) while T_ref {t_ref:.6g} is below it; not a failure")
                counts[status] += 1
                self.rows.append({"phi_deg": key[0], "theta_deg": key[1], "ephi": ephi,
                                  "t_new": _finite_or_none(t_new), "t_ref": _finite_or_none(t_ref),
                                  "rel_diff": _finite_or_none(rel), "status": status, "note": note})
        return _row("transmittance.shared_keys",
                    f"the new table's OutgoingPower its sidecar's t * IngoingPower at every key (to {POWER_REL:g}, "
                    f"exactly 0 when dark), then T = OutgoingPower / IngoingPower on both sides, no flux: "
                    f"|T_new - T_ref| <= {self.tol:g} T_ref where T_ref >= {NOISE_REL:g} of the polarization's largest",
                    failures,
                    f"{counts['PASS']} compared within {self.tol:g}, {counts['noise']} below the band reported as "
                    "noise" + (f" ({noted} with T_new above it, noted on the row)" if noted else ""),
                    {"largest_t_ref": {str(e): _finite_or_none(v) for e, v in largest.items()}, "counts": counts})


# --- entry points ----------------------------------------------------------------------------------------------------

def write_report(result: GridResult) -> None:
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


def compare(new_job: Path, reference_job: Path, t_rel_tol: float = T_REL_TOL, write: bool = True) -> GridResult:
    """Accept ``new_job`` (schema 3, 35 keys) against ``reference_job`` (schema 1, 15 keys) at the nine shared keys
    and, with ``write``, write ``<new_job>/grid_acceptance.json`` (``write_report``); only into a job whose sidecar
    declares schema 3 and carries no conversion mark, so that a swapped call never writes into a 15-key source job
    and nothing is written into a converted dataset (OR-062).

    Raises ``FileNotFoundError`` when a job directory is missing and ``ValueError`` for a tolerance that is not a
    finite positive number (usage errors); every problem with the jobs' contents becomes a failing row instead.
    """
    new_job, reference_job = Path(new_job), Path(reference_job)
    for label, path in (("new", new_job), ("reference", reference_job)):
        if not path.is_dir():
            raise FileNotFoundError(f"the {label} job directory {path} does not exist")
    if isinstance(t_rel_tol, bool) or not isinstance(t_rel_tol, (int, float)) or not (
            math.isfinite(t_rel_tol) and t_rel_tol > 0.0):
        raise ValueError(f"t_rel_tol must be a finite positive number, got {t_rel_tol!r}")
    acceptance = _Acceptance(new_job, reference_job, float(t_rel_tol))
    checks = acceptance.run()
    target = new_job / REPORT_NAME if acceptance.new_reportable else None
    result = GridResult(str(new_job), str(reference_job), float(t_rel_tol), checks, acceptance.rows,
                        report_target=None if target is None else str(target),
                        binding=acceptance_gate.binding_block("grid_acceptance", new_job, reference_job,
                                                              acceptance.inputs.hashes))
    if write:
        write_report(result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bbsim.grid_acceptance", description=__doc__.splitlines()[0])
    parser.add_argument("--new", type=Path, required=True,
                        help="the 3.0 job on the 35-key grid, as the runner wrote it (a 2.0 or converted dataset is "
                             "refused)")
    parser.add_argument("--reference", type=Path, required=True,
                        help="the schema-1 job on the 15-key grid (job_tight1 for the cracks, job_reference1 for the "
                             "round gap)")
    parser.add_argument("--t-rel-tol", type=float, default=T_REL_TOL,
                        help=f"relative tolerance on T at the compared keys (default {T_REL_TOL:g})")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:             # argparse has printed its message
        return 2 if exc.code else 0
    try:
        result = compare(args.new, args.reference, args.t_rel_tol, write=False)
    except (FileNotFoundError, ValueError) as exc:
        print(f"grid_acceptance: {exc}", file=sys.stderr)
        return 2
    print(result.format_rows(), flush=True)     # the table reaches the log before the report is written
    write_report(result)
    print(result.format_footer())
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
