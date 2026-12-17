"""Prepare a registered-only route model from mapped flat or tiled Verilog.

The normal structural provider rejects combinational bypass paths. This
provider explicitly selects and reports a different scope: first-register
timing across sampled routes, with independent minimum path searches.
"""

import json
from collections import defaultdict
from pathlib import Path
from typing import ClassVar

from fabric_timing.configuration.fabric_spec import Fabric
from fabric_timing.configuration.route_settings import Sampling
from fabric_timing.domain.interface import Model
from fabric_timing.export.artifacts import compressed_report
from fabric_timing.measurement.context import Context
from fabric_timing.measurement.physical_inputs import PhysicalInputs
from fabric_timing.programmable.endpoint_graph import EndpointGraph, Endpoints
from fabric_timing.programmable.fixture_writer import FixtureWriter
from fabric_timing.programmable.liberty_tables import read_pins
from fabric_timing.programmable.route_circuit import Cells, RouteCircuit
from fabric_timing.programmable.route_measurement import RouteMeasurement
from fabric_timing.programmable.route_wires import RouteWire
from fabric_timing.tiles.parasitic_network import Fragment, header
from fabric_timing.tiles.spef_parser import read_spef
from fabric_timing.tiles.verilog_parser import Module, read_module


def _instances(module: Module) -> Cells:
    """Collect scalar library pin connections from the assembled design.

    Parameters
    ----------
    module : Module
        Flattened mapped network.

    Returns
    -------
    Cells
        Connected nets indexed by instance and cell pin.
    """
    cells: Cells = {}
    for inst, leaf in module.instances.items():
        pins = {}
        for pin, bits in leaf.connections.items():
            if len(bits) > 1:
                raise ValueError(f"{inst}/{pin}: sampling requires scalar leaf pins")
            if bits:
                pins[pin] = bits[0]
        # Physical fillers and decaps may have no signal pins or timing view.
        if pins:
            cells[inst] = leaf.kind, pins
    return cells


def _ports(module: Module, fabric: Fabric) -> tuple[dict[str, str], dict[str, str]]:
    """Identify physical ports before excluding static and clock roles.

    Parameters
    ----------
    module : Module
        Assembled macro.
    fabric : Fabric
        Declared pin roles.

    Returns
    -------
    tuple
        All physical directions and the subset of functional data pins.
    """
    raw = module.port_bits()
    if "B" in raw.values():
        raise ValueError("Bidirectional ports need a directional model")
    pins = {pin: "input" if direction == "I" else "output" for pin, direction in raw.items()}
    for root in fabric.clocks:
        if pins.get(root) != "input":
            raise ValueError(f"Unknown input clock {root}")
    special = set(fabric.static) | set(fabric.clocks) | set(fabric.forwarded)
    if not special <= pins.keys() or any(pins[p] != "output" for p in fabric.forwarded):
        raise ValueError("Static or forwarded pin missing or incorrectly declared")
    return pins, {p: d for p, d in pins.items() if p not in special}


class ProgrammableProvider:
    """Sample mapped paths between interface pins and first registers.

    Parameters
    ----------
    settings : Sampling
        Explicit register cell and endpoint selection policy.
    """

    supports_tile_spefs: ClassVar[bool] = True

    def __init__(self, settings: Sampling) -> None:
        """Select the data register and sampling settings.

        Parameters
        ----------
        settings : Sampling
            Policy shared by all corners.
        """
        self.settings = settings

    def _circuit(
        self, context: Context, module: Module, rc: dict[str, Fragment]
    ) -> tuple[RouteCircuit, Endpoints]:
        """Trace register endpoints and sample paths without reading a route cache.

        Parameters
        ----------
        context : Context
            Corner and port roles.
        module : Module
            Assembled netlist with scalar leaf pins.
        rc : dict
            Extracted nets by name.

        Returns
        -------
        tuple
            Circuit for the shared sampler and its reachability record.
        """
        fabric = context.project.fabric
        reg = self.settings.register
        pins, data = _ports(module, fabric)
        cells = _instances(module)
        meta = read_pins(context.corner.libraries, {kind for kind, _ in cells.values()})
        ffs = {inst: nets for inst, (kind, nets) in cells.items() if kind == reg.name}
        if not ffs:
            raise ValueError(f"No {reg.name} registers in {fabric.top}")
        graph = EndpointGraph(
            cells,
            meta,
            ffs,
            closed_cells=reg.ignored_cells,
            register_pins=(reg.data, reg.output, reg.clock),
        )
        found = graph.discover(
            data, fabric.clocks, forwarded=fabric.forwarded, controls=self.settings.ties
        )
        if found.forwarded_clocks != fabric.forwarded:
            raise ValueError("Forwarded clock source disagrees with connectivity")
        # A unique endpoint can still hide several mux paths. Only a bare
        # wire to one register is safe to measure as fixed data. This keeps
        # measured RC and avoids a graph-wide hold bound on a known path.
        samples = graph.nearby(found, self.settings.paths_per_pin, include_direct=True)
        direct = {r["pin"]: r["ff"] for r in samples if not r["steps"] and r["pin"] in found.direct}
        routes = [r for r in samples if r["pin"] not in direct]
        receiver: defaultdict[str, float] = defaultdict(float)
        for kind, nets in cells.values():
            for pin, net in nets.items():
                direction, load = meta[kind][pin]
                if direction == "input":
                    receiver[net] += load
        caps = {
            p: receiver[p] + (sum(rc[p].capacitances.values()) if p in rc else 0.0) for p in pins
        }
        circuit = RouteCircuit(
            top=fabric.top,
            pins=pins,
            data=data,
            cells=cells,
            meta=meta,
            ffs=ffs,
            register=reg,
            register_clocks=found.register_clocks,
            forwarded=found.forwarded_clocks,
            selected=found.clock_nets | direct.keys(),
            direct=direct,
            candidates=found.candidates,
            routes=routes,
            receiver_cap=receiver,
            input_caps=caps,
            ties=self.settings.ties,
            area=fabric.area,
        )
        circuit.check_routes()
        return circuit, found

    def measure(self, context: Context) -> Model:
        """Run registered timing and report the scope of each sampled view.

        Parameters
        ----------
        context : Context
            Mapped design, worker resources, output directory and corner.

        Returns
        -------
        Model
            Registered timing with a list of combinational outputs outside coverage.
        """
        fabric = context.project.fabric
        if fabric.case_analysis:
            raise ValueError(
                "Use structural timing for case analysis or supply a configured netlist"
            )
        physical = PhysicalInputs.resolve(fabric, context.corner)
        # Also assemble single-level flat designs to resolve aliases and use
        # the same terminal names for extracted and deliberately ideal wires.
        netlist, spef, ideal = physical.assembly.build_with_coverage(context.work / "mapped")
        module = read_module(netlist, fabric.top)
        fragments = {frag.name: frag for frag in read_spef(spef, fabric.top)}
        circuit, found = self._circuit(context, module, fragments)
        missing = circuit.nets - fragments.keys()
        if spef and missing:
            self._check_missing(circuit, missing, ideal)
        print(
            f"{context.corner.name}  sampled registered paths only. "
            f"{len(found.feedthroughs)} possible bypass outputs excluded. "
            f"{len(missing)} selected nets use ideal wires.",
            flush=True,
        )
        trees = {net: RouteWire(net, fragments.get(net)) for net in circuit.nets}
        FixtureWriter(circuit, trees, header(fabric.top)).write(context.work)
        self._reports(context.reports, circuit, found)
        model = RouteMeasurement(circuit).measure(context)
        model.details.update(
            inputs_sha256=physical.hashes(),
            parasitics=physical.coverage(),
            mode="sampled registered paths only",
            excluded_feedthrough_outputs=sorted(found.feedthroughs),
            selected_ideal_nets=sorted(missing),
            paths_per_pin=self.settings.paths_per_pin,
            register_cell=self.settings.register.name,
            register_ties=self.settings.ties,
            tile_types=len(fabric.tiles),
        )
        return model

    @staticmethod
    def _check_missing(circuit: RouteCircuit, missing: set[str], ideal: frozenset[str]) -> None:
        """Accept omitted levels without masking holes in a supplied extraction.

        Parameters
        ----------
        circuit : RouteCircuit
            Flattened physical wiring.
        missing : set
            Required nets with no SPEF records.
        ideal : frozenset
            Terminals entirely in unextracted views.
        """
        # A net whose only terminal is a cell output carries no wire, so extraction omits it.
        terminals: defaultdict[str, list[str]] = defaultdict(list)
        for kind, pins in circuit.cells.values():
            for pin, net in pins.items():
                if net in missing:
                    terminals[net].append(circuit.meta[kind][pin][0])
        for inst, (_, pins) in circuit.cells.items():
            for pin, net in pins.items():
                if net not in missing or f"{inst}/{pin}" in ideal:
                    continue
                if terminals[net] != ["output"] or net in circuit.pins:
                    raise ValueError(f"Missing selected SPEF net {net} at {inst}/{pin}")

    @staticmethod
    def _reports(directory: Path, circuit: RouteCircuit, found: Endpoints) -> None:
        """Keep enough evidence to audit the sampled route identities.

        Parameters
        ----------
        directory : Path
            Reports for this corner.
        circuit : RouteCircuit
            Model with the route order used by the fixtures.
        found : Endpoints
            Selected endpoint and register clock relationships.
        """
        with compressed_report(directory / "selection.json.gz") as out:
            json.dump(
                {
                    **found.selection(),
                    "register_clocks": found.register_clocks,
                    "fixed_pins": circuit.direct,
                },
                out,
                sort_keys=True,
            )
        with compressed_report(directory / "route_paths.json.gz") as out:
            json.dump(circuit.routes, out, sort_keys=True)
