"""Verify clock and placement scoping independently of sampled route filters."""

import csv
import gzip
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from fabric_timing import (
    Context,
    Corner,
    EndpointGraph,
    Fabric,
    Grid,
    Project,
    RegisterCell,
    RouteCircuit,
    RouteMeasurement,
)
from fabric_timing.programmable.fixed_boundary import Boundary, Sample
from fabric_timing.programmable.liberty_tables import read_pins
from fabric_timing.programmable.minimum_search import Bounds, MinimumSearch, RegisterClocks
from fabric_timing.programmable.route_circuit import Cells
from fabric_timing.programmable.search_workers import SearchWorkers
from tests.support.workspace import Workspace


def _circuit(*, local: bool, shortcut: bool = True) -> RouteCircuit:
    """Build two inputs and outputs physically connected to all four registers.

    Parameters
    ----------
    local : bool
        Restrict pin pair zero to a, c and d, and pair one to b.
    shortcut : bool, optional
        Connect the fast mux input, always excluded from late samples.

    Returns
    -------
    RouteCircuit
        All physical loads and arcs, plus one sample per allowed clock and pin.
    """
    register = RegisterCell("sg13cmos5l_dfrbpq_1")
    mux, buf = "sg13cmos5l_mux2_1", "sg13cmos5l_buf_1"
    ffs = {ff: {"D": "data", "Q": f"q{ff}", "CLK": "side" if ff == "d" else "row"} for ff in "abcd"}
    cells: Cells = {ff: (register.name, ports) for ff, ports in ffs.items()}
    cells.update(
        choose=(mux, {"A0": "i0", "A1": "i1", "S": "s0", "X": "in_net"}),
        direct=(buf, {"A": "in_net", "X": "fast"}),
        first=(buf, {"A": "in_net", "X": "middle"}),
        second=(buf, {"A": "middle", "X": "slow"}),
        capture=(
            mux,
            {"A0": "fast" if shortcut else "1'b0", "A1": "slow", "S": "s1", "X": "data"},
        ),
        pair0=(mux, {"A0": "qa", "A1": "qb", "S": "s2", "X": "ab"}),
        pair1=(mux, {"A0": "qc", "A1": "qd", "S": "s3", "X": "cd"}),
        launch=(mux, {"A0": "ab", "A1": "cd", "S": "s4", "X": "out_net"}),
        out0=(buf, {"A": "out_net", "X": "o0"}),
        out1=(buf, {"A": "out_net", "X": "o1"}),
    )
    meta = read_pins((Workspace.typical_lib,), {mux, buf, register.name})
    data = {"i0": "input", "o0": "output", "i1": "input", "o1": "output"}
    graph = EndpointGraph(cells, meta, ffs)
    found = graph.discover(data, ("row", "side"))
    if local:
        # Candidate order may differ even when two pins share a scope.
        found = replace(
            found,
            candidates={"i0": ["a", "c", "d"], "o0": ["d", "c", "a"], "i1": ["b"], "o1": ["b"]},
        )
    # Keep c in the permitted placement region but omit it from the samples.
    routes = graph.nearby(found, count=1, eligible={"a", "b", "d"}, excluded_nets={"fast"})
    design = RouteCircuit(
        top="muxbank",
        pins={**data, "row": "input", "side": "input"},
        data=data,
        cells=cells,
        meta=meta,
        ffs=ffs,
        register=register,
        register_clocks=found.register_clocks,
        forwarded={},
        selected=found.clock_nets,
        direct={},
        candidates=found.candidates,
        routes=routes,
        receiver_cap={},
        input_caps={},
        local=local,
    )
    design.check_routes()
    return design


def _context(directory: Path) -> Context:
    """Supply the nominal library with an adapter-owned sampling policy.

    Parameters
    ----------
    directory : Path
        Scratch directory for witness reports.

    Returns
    -------
    Context
        Context with no project-level sampling settings. These pure Python
        searches use synthetic clock measurements and never invoke OpenSTA.
    """
    corner = Corner("typ", (Workspace.typical_lib,))
    fabric = Fabric("muxbank", ("row", "side"), source={})
    grid = Grid(clock=(0.0, 0.1))
    project = Project(fabric, (corner,), Path(sys.executable), grid=grid)
    return Context(project, corner, directory, directory, 1)


def _clocks() -> list[RegisterClocks]:
    """Make b the limiting register on row only at the second slew.

    Returns
    -------
    list
        Synthetic register arrival and slew pairs, in ns.
    """
    first: RegisterClocks = {
        "a": (0.25, 0.5, 0.1, 0.1),
        "b": (0.65, 0.8, 0.1, 0.1),
        "c": (0.5, 1.2, 0.1, 0.1),
        "d": (0.05, 2.0, 0.1, 0.1),
    }
    return [first, {**first, "b": (0.1, 1.5, 0.1, 0.1)}]


def _bounds(
    measurement: RouteMeasurement, context: Context, clocks: list[RegisterClocks]
) -> tuple[dict[str, list[Bounds]], int]:
    """Bound every scope serially and, where fork works, in one forked worker, which must agree.

    Parameters
    ----------
    measurement : RouteMeasurement
        Measurement holding the circuit.
    context : Context
        Cell libraries and clock list.
    clocks : list
        Synthetic register arrival and slew pairs.

    Returns
    -------
    tuple
        Per-source bounds and number of edges in the shared graph.
    """
    design = measurement.design
    search = MinimumSearch(design, context.corner.libraries, design.register)
    scopes = measurement._scopes(context)
    bounds = SearchWorkers.serial(search, scopes, clocks)
    if not SearchWorkers.unsupported():
        with SearchWorkers.start(search, 1) as pool:
            assert SearchWorkers.parallel(pool, 1, scopes, clocks) == bounds
    return bounds, search.arc_count


def test_local_registers_share_a_clock_without_affecting_other_pins(tmp_path: Path) -> None:
    """Retain unsampled local registers and keep disallowed registers out of each arc."""
    context = _context(tmp_path)
    clocks = _clocks()
    local = RouteMeasurement(_circuit(local=True))
    full = RouteMeasurement(_circuit(local=False))
    assert local._groups("row") == {("a", "c"): ["i0", "o0"], ("b",): ["i1", "o1"]}
    assert len(full._groups("row")) == 1
    scoped, arcs = _bounds(local, context, clocks)
    unrestricted, all_arcs = _bounds(full, context, clocks)
    assert arcs == all_arcs > 0
    for edge in ("rise", "fall"):
        for row in scoped["row"]:
            assert row["i0", edge][1] == "c"
            assert row["o0", edge][1] == "a"
            assert row["i1", edge][1] == row["o1", edge][1] == "b"
        for row in scoped["side"]:
            assert {pin for pin, _ in row} == {"i0", "o0"}
            assert row["i0", edge][1] == row["o0", edge][1] == "d"
        # Each pair has a disallowed same-clock endpoint that would win
        # without the placement guarantee at one of the two slews.
        for index, suffix in enumerate(("1", "0")):
            before, after = unrestricted["row"][index], scoped["row"][index]
            assert before["i" + suffix, edge][0] > after["i" + suffix, edge][0]
            assert before["o" + suffix, edge][0] < after["o" + suffix, edge][0]
    local._reports(context, clocks, scoped)
    with gzip.open(tmp_path / "minimum_paths.csv.gz", "rt") as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == 24
    for witness in rows:
        assert witness["register"] in local.design.candidates[witness["pin"]]
        assert local.design.register_clocks[witness["register"]] == witness["clock"]


def test_excluded_capture_shortcuts_still_limit_hold(tmp_path: Path) -> None:
    """Check that only disconnecting the fast leg can relax its hold bound."""
    context = _context(tmp_path)
    design = _circuit(local=True)
    assert all(step["out_net"] != "fast" for r in design.routes for step in r["steps"])
    with_shortcut, _ = _bounds(RouteMeasurement(design), context, _clocks())
    cut = RouteMeasurement(_circuit(local=True, shortcut=False))
    without_shortcut, _ = _bounds(cut, context, _clocks())
    for root, table in with_shortcut.items():
        for row, control in zip(table, without_shortcut[root], strict=True):
            for key, (value, _) in row.items():
                if design.data[key[0]] == "input":
                    assert value > control[key][0]
                else:
                    assert value == control[key][0]


def test_register_maps_are_shared_only_after_validation(tmp_path: Path) -> None:
    """Share equal maps within one slew and reject register times that vary with load."""
    context = _context(tmp_path)
    measurement = RouteMeasurement(_circuit(local=False))
    clocks = _clocks()
    points = list(context.project.grid.points())
    samples = [Sample(clocks[i].copy(), {}, {}) for i, *_ in points]
    with ThreadPoolExecutor(1) as pool, patch.object(Boundary, "measure") as measure:
        measure.side_effect = samples
        grid, registers = measurement._boundary(context, pool)
        assert registers == clocks
        assert all(point.registers is registers[i] for (i, _), point in grid.items())

        samples[-1] = Sample(clocks[0], {}, {})
        measure.side_effect = samples
        with pytest.raises(ValueError, match="dependence of register clocks"):
            measurement._boundary(context, pool)
