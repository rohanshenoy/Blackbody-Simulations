"""The exit lattice a canonical rectangle exports, predicted without AEDT, and the one comparison of an exit lattice
with a predicted one (HF-045, HF-057). The planner, a plan task's runner and the array_run check all use these, so they
refuse the same lattices. Every refusal is a ``LatticeError``."""
from __future__ import annotations

import math
import sys
from collections.abc import Sequence

from bbsim.config import ExitFieldConfig, RunConfig

LATTICE_SOURCE = "config.geometry.expected_box_size_mm"
AREA_REL = 1e-6                  # the rectangle's area against expected_face_area_mm2 (geometry.check_face_area's)


class LatticeError(ValueError):
    """The config gives no lattice this module can predict, or a step that cannot step one."""


def canonical_extent(cfg: RunConfig) -> tuple[float, float, float]:
    """The frozen box's extents along the exit axes (p, l, g), in mm: ``geometry.expected_box_size_mm`` projected on
    ``exit_cs_x``, ``exit_cs_y`` and their cross product (``dataset_record.exit_axes``). ``LatticeError`` without a
    box, or without a positive extent along l and g."""
    import numpy as np

    from bbsim.dataset_record import exit_axes

    box = cfg.geometry.expected_box_size_mm
    if box is None:
        raise LatticeError("the frozen config gives no geometry.expected_box_size_mm, so the plan's canonical "
                           "rectangle (its lattice and its entrance area A) cannot be derived")
    sizes = np.asarray(box, dtype=float)
    p, l, g = (float(np.sum(np.abs(row) * sizes)) for row in exit_axes(cfg.geometry.exit_cs_x, cfg.geometry.exit_cs_y))
    if not all(math.isfinite(v) and v > 0.0 for v in (l, g)):
        raise LatticeError(f"the frozen box {list(box)} mm has no positive extent along l and g ({l!r}, {g!r} mm)")
    return p, l, g


def _lattice_step(value: object, what: str) -> float:
    """A lattice step in mm: a finite, positive and normal float (a subnormal one would overflow the node count)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LatticeError(f"{what} must be a number of mm, got {value!r}")
    step = float(value)
    if not (math.isfinite(step) and step > 0.0):
        raise LatticeError(f"{what} {value!r} mm must be a finite positive number")
    if step < sys.float_info.min:
        raise LatticeError(f"{what} {value!r} mm is subnormal, too small to step a lattice")
    return step


def predict_exit_lattice(cfg: RunConfig, effective_l_resolution_mm: float) -> dict:
    """The exit lattice a task of ``cfg`` exports at the step along l ``effective_l_resolution_mm``, without AEDT.

    The config must describe the canonical rectangle (rectangles only, HF-057): ``geometry.expected_box_size_mm``
    given, no rotational symmetry (a disc), no curved-wall facets (``solver.wall_normal_deviation_deg``), no hand-set
    ``exit_field.boundary_mm``, and any ``geometry.expected_face_area_mm2`` equal to the rectangle's l x g to
    ``AREA_REL``. Its face, the four corners (0, +-l/2, +-g/2) in the exit frame (x_e, y_e, z_e) = (p, l, g), goes
    through the runner's own ``extract.exit_grid`` with the config's resolution and index 1 replaced, so each face axis
    gets HF-045's fitted step. Returns ``{lo_mm, hi_mm, step_mm, counts, fitted, extent_mm (p, l, g), entrance_area_mm2,
    extent_source}``, bounds centred on the exit face. Every refusal is a ``LatticeError``, a non-finite, non-positive
    or subnormal step at once."""
    import numpy as np

    from bbsim.extract import ExitFaceGeometry, classify_cross_section, exit_grid

    geometry = cfg.geometry
    shape = []
    if "rotational" in geometry.symmetry:
        shape.append("geometry.symmetry declares rotational, which a disc has")
    if cfg.solver.wall_normal_deviation_deg is not None:
        shape.append(f"solver.wall_normal_deviation_deg = {cfg.solver.wall_normal_deviation_deg!r} sets the facets "
                     "of a curved wall")
    if cfg.exit_field.boundary_mm is not None:
        shape.append("exit_field.boundary_mm sets the lattice's bounds by hand, not from the face")
    if shape:
        raise LatticeError("the plan predicts the exit lattice of a canonical rectangle only (HF-057): "
                           + "; ".join(shape))
    p, l, g = canonical_extent(cfg)
    area = l * g
    declared = geometry.expected_face_area_mm2
    if declared is not None and not abs(float(declared) - area) <= AREA_REL * area:
        raise LatticeError(f"geometry.expected_face_area_mm2 = {declared!r} mm2 is not the rectangle's l x g = "
                           f"{area!r} mm2 of geometry.expected_box_size_mm {list(geometry.expected_box_size_mm)} mm "
                           f"(to {AREA_REL:g} relative): the face is not that rectangle")
    resolution = [float(v) for v in cfg.exit_field.resolution_mm]
    resolution[1] = _lattice_step(effective_l_resolution_mm, "the effective step along l")
    for axis, extent, name in ((1, l, "l"), (2, g, "g")):
        if resolution[axis] > 0.0 and not math.isfinite(extent / _lattice_step(resolution[axis],
                                                                                f"the step along {name}")):
            raise LatticeError(f"the step along {name} {resolution[axis]!r} mm gives no finite node count over "
                               f"{extent!r} mm")
    points = np.array([[0.0, y, z] for y in (-l / 2.0, l / 2.0) for z in (-g / 2.0, g / 2.0)])
    face = ExitFaceGeometry(points, 4, "vertices", classify_cross_section(points, 4), 0.0)
    if face.cross_section["shape"] != "rectangle":
        raise LatticeError(f"the box's exit face {l!r} x {g!r} mm does not classify as a rectangle "
                           f"({face.cross_section['shape']})")
    grid = exit_grid(face, ExitFieldConfig(resolution_mm=tuple(resolution), edge_samples=cfg.exit_field.edge_samples))
    return {"lo_mm": [float(v) for v in grid.lo_mm], "hi_mm": [float(v) for v in grid.hi_mm],
            "step_mm": [float(v) for v in grid.step_mm], "counts": [int(n) for n in grid.counts],
            "fitted": [bool(f) for f in grid.fitted], "extent_mm": [p, l, g], "entrance_area_mm2": area,
            "extent_source": LATTICE_SOURCE}


def node_tol_mm(step: float) -> float:
    """A lattice bound's tolerance on an exit axis, in mm: ``dataset_v2.NODE_TOL`` of the axis's step, or on the
    stepless x_e axis the exit-plane tolerance ``extract.PLANE_TOL_M`` (HF-045, CDX-023)."""
    from bbsim.dataset_v2 import NODE_TOL
    from bbsim.extract import PLANE_TOL_M

    return NODE_TOL * step if step > 0.0 else PLANE_TOL_M * 1e3


def lattice_problems(what: str, lo: Sequence[float], hi: Sequence[float], step: Sequence[float],
                     counts: Sequence[int], plan_lo: Sequence[float], plan_hi: Sequence[float],
                     plan_step: Sequence[float], plan_counts: Sequence[int],
                     axes: Sequence[int] = (0, 1, 2)) -> list[str]:
    """How the lattice ``what`` (``lo``, ``hi``, ``step``, ``counts`` along x_e, y_e, z_e, in mm) differs from the
    plan's predicted one, on each axis of ``axes``: its bounds to ``node_tol_mm`` of the plan's step, its step to
    ``dataset_v2.NODE_TOL`` of the plan's step, its node count exactly. The one comparison of an exit lattice with the
    plan's: the runner's check of the exit face before the solve and the array_run check's ``exit_grid`` row after it
    both call it, so they refuse the same lattices (HF-045, HF-057)."""
    from bbsim.dataset_v2 import NODE_TOL

    problems = []
    for axis in axes:
        name = ("x_e", "y_e", "z_e")[axis]
        tol = node_tol_mm(plan_step[axis])
        if not (abs(lo[axis] - plan_lo[axis]) <= tol and abs(hi[axis] - plan_hi[axis]) <= tol):
            problems.append(f"{what} spans {lo[axis]!r} to {hi[axis]!r} mm along {name}, the plan's lattice "
                            f"{plan_lo[axis]!r} to {plan_hi[axis]!r} mm")
        if not abs(step[axis] - plan_step[axis]) <= NODE_TOL * plan_step[axis]:
            problems.append(f"{what} steps {step[axis]!r} mm along {name}, the plan's lattice "
                            f"{plan_step[axis]!r} mm")
        if counts[axis] != plan_counts[axis]:
            problems.append(f"{what} has {counts[axis]} nodes along {name}, the plan's lattice "
                            f"{plan_counts[axis]}")
    return problems
