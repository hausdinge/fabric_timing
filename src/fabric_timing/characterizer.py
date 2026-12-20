"""Coordinate measurement, file generation and OpenSTA readback.

The Python API and CLI share this runner. A release only becomes visible
after all requested corners agree on the interface and pass readback.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from fabric_timing.configuration.settings import Corner, Project
from fabric_timing.domain.interface import Model
from fabric_timing.export.artifacts import save_manifest, save_measurement
from fabric_timing.export.liberty import Writer
from fabric_timing.export.readback import ArcKey, check, expected_minima
from fabric_timing.export.sdc import loader
from fabric_timing.hierarchical.boundary_readback import verify_parent
from fabric_timing.hierarchical.parent_provider import Hierarchical
from fabric_timing.measurement.context import Context, Provider
from fabric_timing.measurement.structural import Structural
from fabric_timing.programmable.mapped_routes import ProgrammableProvider


def _coverage(model: Model) -> Iterator[tuple[str, ...]]:
    """Describe corner-independent connectivity, including each reset check.

    Parameters
    ----------
    model : Model
        Validated interface for one corner.

    Yields
    ------
    tuple of str
        Pin roles and active checks in stable order without electrical values.
    """
    for name, pin in sorted(model.pins.items()):
        yield name, pin.direction, pin.role
        for source, arc in sorted(pin.arcs.items()):
            for edge, metrics in sorted(arc.tables.items()):
                yield name, source, arc.sense or "", edge, *sorted(metrics)


class Characterizer:
    """Generate a timing interface from a structural or external measurement flow.

    Parameters
    ----------
    project : Project
        Validated fabric, corners and measurement settings.
    provider : Provider or None, optional
        Measurement implementation. Structural netlists use the built-in
        provider by default. External sources require an explicit provider.
    jobs : int, optional
        Maximum concurrent OpenSTA measurements within each corner.
    search_jobs : int, optional
        Minimum-search processes within each corner. One searches serially.
    """

    def __init__(
        self,
        project: Project,
        provider: Provider | None = None,
        *,
        jobs: int = 4,
        search_jobs: int = 1,
    ) -> None:
        """Select the measurement provider and validate the worker count.

        Parameters
        ----------
        project : Project
            Shared measurement settings.
        provider : Provider or None, optional
            Custom adapter, if required by the configured source.
        jobs : int, optional
            Positive limit on concurrent OpenSTA measurements.
        search_jobs : int, optional
            Positive limit on forked minimum-search processes.
        """
        if jobs < 1:
            raise ValueError("jobs must be positive")
        if search_jobs < 1:
            raise ValueError("search_jobs must be positive")
        if project.sampling is not None:
            if provider is not None:
                raise ValueError("Choose either sampling or an external provider")
            provider = ProgrammableProvider(project.sampling)
        if project.corners[0].macros:
            if provider is not None and not isinstance(provider, Hierarchical):
                raise ValueError("Child macro views require the hierarchical provider")
            provider = provider or Hierarchical()
        if provider is None:
            if project.fabric.source is not None:
                raise ValueError("An external source requires an explicit provider")
            provider = Structural()
        if project.fabric.source is not None and not project.use_spef:
            keys = getattr(provider, "parasitic_inputs", None)
            if keys is None:
                raise ValueError("This provider does not declare how to omit its SPEF inputs")
            # External providers own their file vocabulary. Never guess which
            # application paths name optional RC data.
            source = {k: v for k, v in project.fabric.source.items() if k not in keys}
            project = replace(project, fabric=replace(project.fabric, source=source))
        self.project = project
        self.provider = provider
        self.jobs = jobs
        self.search_jobs = search_jobs

    def measure(self, corner: Corner, work: Path, reports: Path) -> Model:
        """Measure one corner and save the validated tables and load limits.

        Parameters
        ----------
        corner : Corner
            Libraries, parasitics and margin for the measurement.
        work : Path
            Scratch directory for the provider and OpenSTA.
        reports : Path
            Destination for retained evidence and the serialized model.

        Returns
        -------
        Model
            Interface on the project's grid with validated arcs and limits.
        """
        if not self.project.use_spef:
            corner = replace(corner, spef=None, tile_spefs={})
        if corner.tile_spefs and not getattr(self.provider, "supports_tile_spefs", False):
            raise ValueError("This provider does not support per-corner tile_spefs")
        work = Path(work).resolve()
        reports = Path(reports).resolve()
        work.mkdir(parents=True, exist_ok=True)
        reports.mkdir(parents=True, exist_ok=True)
        context = Context(self.project, corner, work, reports, self.jobs, self.search_jobs)
        result = self.provider.measure(context)
        if result.name != self.project.fabric.top or result.grid != self.project.grid:
            raise ValueError("Wrong top or sweep returned by measurement provider")
        result.validate(self.project.fabric.clocks, self.project.max_transition_ns)
        if self.project.clock_tree:
            for name in self.project.fabric.clocks:
                if not result.pins[name].tree:
                    raise ValueError(f"Missing requested clock insertion tables for {name}")
        if not self.project.use_spef:
            result.details["spef_disabled"] = True
        save_measurement(result, reports, self.project.max_transition_ns)
        return result

    def generate(self, output: Path | str, *, corners: tuple[str, ...] | None = None) -> Path:
        """Publish verified Liberty, SDC and measurement reports together.

        Parameters
        ----------
        output : Path or str
            New or empty destination directory.
        corners : tuple of str or None, optional
            Selected view names. Defaults to all configured views.

        Returns
        -------
        Path
            Absolute path to the completed release.

        Raises
        ------
        FileExistsError
            If the destination already contains results.
        ValueError
            If a corner is unknown or the measured views are inconsistent.
        """
        destination = Path(output).resolve()
        names = [corner.name for corner in self.project.corners]
        if corners is not None and (not corners or set(corners) - set(names)):
            raise ValueError(f"Choose from {names}")
        selected = [
            corner for corner in self.project.corners if corners is None or corner.name in corners
        ]
        if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
            raise FileExistsError(f"Choose a new or empty output directory: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Keep staging on the target filesystem so the final rename is atomic.
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".build-") as tmp:
            work = Path(tmp)
            root = work / "release"
            records = {}
            minima: dict[ArcKey, float] = {}
            reference = None
            for corner in selected:
                reports = root / "reports" / corner.name
                print(f"{corner.name}  characterizing {self.project.fabric.top}", flush=True)
                model = self.measure(corner, work / corner.name, reports)
                if len(selected) > 1:
                    if reference is None:
                        reference = tuple(_coverage(model))
                    elif reference != tuple(_coverage(model)):
                        raise ValueError("Pin roles or clock connectivity differ between views")
                records[corner.name] = Writer(self.project, corner, model).write(root)
                minima.update(expected_minima(model, corner))
                if corner.macros:
                    print(f"{corner.name}  verifying reloaded parent interface", flush=True)
                    verify_parent(
                        self.project, corner, model, root, work / corner.name / "reload", self.jobs
                    )
                # The next corner may be large. Only connectivity, provenance
                # and the scalar early bounds are needed after this point.
                del model

            (root / "apply_corners.tcl").write_text(loader(self.project))
            check(self.project, selected, root, work, minima)
            save_manifest(self.project, root, records)
            root.rename(destination)
        return destination
