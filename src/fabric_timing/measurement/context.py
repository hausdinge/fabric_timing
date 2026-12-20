"""A measurement adapter receives the same context from Python or the CLI."""

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from fabric_timing.configuration.settings import Corner, Project
from fabric_timing.domain.interface import Model
from fabric_timing.hierarchical.child_views import constraints
from fabric_timing.measurement.child_clocks import ChildClocks
from fabric_timing.measurement.clock_pulse import PulseAnalyzer
from fabric_timing.measurement.opensta import Sta


@dataclass(frozen=True)
class Context:
    """Supply one measurement provider with isolated per-corner resources.

    Parameters
    ----------
    project : Project
        Validated configuration shared by all corners.
    corner : Corner
        Libraries and parasitic overrides for this run.
    work : Path
        Scratch space removed after generation.
    reports : Path
        Destination for evidence to keep with the published model.
    jobs : int
        Maximum parallel measurement workers.
    search_jobs : int, optional
        Minimum-search processes. One searches in the measuring process.
    """

    project: Project
    corner: Corner
    work: Path
    reports: Path
    jobs: int
    search_jobs: int = 1

    @property
    def sta(self) -> Sta:
        """Create an isolated runner for the current view.

        Returns
        -------
        Sta
            OpenSTA runner rooted in this corner's scratch directory.
        """
        return Sta(self.project.sta, self.work)

    @property
    def child_constraints(self) -> str:
        """Bind each child timing view to its linked instance.

        Returns
        -------
        str
            Tcl to apply after every fresh link, empty for flat designs.
        """
        return constraints(self.corner)

    def pulses(
        self,
        model: Model,
        netlist: Path,
        spef: Path | None,
        top: str,
        *,
        ideal_drivers: frozenset[str] = frozenset(),
    ) -> None:
        """Attach requested pulse widths and insertion delays to clock pins.

        Parameters
        ----------
        model : Model
            Interface updated in place for each declared clock.
        netlist : Path
            Linked design used to trace the clock network.
        spef : Path or None
            Parasitics for the same hierarchy, if available.
        top : str
            Module to link in the measurement netlist.
        ideal_drivers : frozenset of str, optional
            Terminals wired entirely within intentionally unextracted views.
        """
        if not (self.project.pulse or self.project.clock_tree):
            return
        self.reports.mkdir(exist_ok=True, parents=True)
        macros = self.corner.macros
        children = ChildClocks.read(macros) if macros else None
        constraints_tcl = self.child_constraints
        for i, clock in enumerate(self.project.fabric.clocks):
            work = self.work / f"pulse_{i}"
            analyzer = PulseAnalyzer(
                self.project.sta,
                self.corner.libraries,
                netlist,
                spef,
                top,
                clock,
                work,
                tuple(self.project.fabric.case_analysis.items()),
                children=children,
                child_constraints=constraints_tcl,
                forwarded=tuple(
                    pin for pin, root in self.project.fabric.forwarded.items() if root == clock
                ),
            )
            pin = model.pins[clock]
            pin.pulse, pin.tree = analyzer.characterize(
                self.project.grid.clock,
                pulse=self.project.pulse,
                tree=bool(self.project.clock_tree),
                ideal_drivers=ideal_drivers,
            )
            if pin.pulse is not None:
                shutil.copyfile(work / "witnesses.csv", self.reports / f"pulse_{clock}.csv")
            if pin.tree is not None:
                shutil.copyfile(work / "insertions.csv", self.reports / f"tree_{clock}.csv")
            if children and (work / "children.csv").is_file():
                shutil.copyfile(work / "children.csv", self.reports / f"child_clocks_{clock}.csv")


@runtime_checkable
class Provider(Protocol):
    """Define the measurement contract shared by built-in and external providers.

    Notes
    -----
    An adapter accepting per-type corner overrides declares
    ``supports_tile_spefs = True``. An adapter supporting ideal-wire runs
    lists the optional source keys in ``parasitic_inputs``. Omitting either
    declaration rejects requests for that feature before measurement.
    """

    def measure(self, context: Context) -> Model:
        """Measure the interface at one process corner.

        Parameters
        ----------
        context : Context
            Corner configuration, scratch directory and persistent reports.

        Returns
        -------
        Model
            Pin inventory and timing tables on the requested grid.
        """
        ...
