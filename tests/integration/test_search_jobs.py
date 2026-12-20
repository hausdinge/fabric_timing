"""Check search graph lifetime and release equivalence across execution modes."""

import gc
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import partialmethod
from pathlib import Path
from weakref import ReferenceType, ref

import pytest

from fabric_timing import Characterizer, Project
from fabric_timing.configuration.register_cell import RegisterCell
from fabric_timing.measurement.context import Context
from fabric_timing.programmable import route_measurement
from fabric_timing.programmable.minimum_search import Bounds, MinimumSearch, RegisterClocks
from fabric_timing.programmable.route_circuit import RouteCircuit
from fabric_timing.programmable.route_measurement import RouteMeasurement
from fabric_timing.programmable.search_workers import SearchWorkers
from tests.support.workspace import Workspace


class _SearchProbe:
    """Track the parent graph without extending its lifetime."""

    def __init__(self) -> None:
        """Keep the real hooks and record each search mode."""
        self.real_start = SearchWorkers.start
        self.real_reports = RouteMeasurement._reports
        self.workers: list[int] = []
        self.graphs: list[ReferenceType[MinimumSearch]] = []
        self.released: list[bool] = []

    def build(
        self, design: RouteCircuit, libraries: tuple[Path, ...], register: RegisterCell
    ) -> MinimumSearch:
        """Observe the graph constructed in either mode.

        Parameters
        ----------
        design, libraries, register
            Circuit, timing tables and register definition for the search.

        Returns
        -------
        MinimumSearch
            Real search graph for the corner.
        """
        graph = MinimumSearch(design, libraries, register)
        self.graphs.append(ref(graph))
        return graph

    def check_reports(
        self,
        measurement: RouteMeasurement,
        context: Context,
        registers: list[RegisterClocks],
        bounds: dict[str, list[Bounds]],
    ) -> None:
        """Check reachability before generating the real reports.

        Parameters
        ----------
        measurement, context, registers, bounds
            Measurement and its original reporting inputs.
        """
        gc.collect()
        graph = self.graphs.pop()
        self.released.append(graph() is None)
        self.real_reports(measurement, context, registers, bounds)

    def start(self, search: MinimumSearch, workers: int) -> ProcessPoolExecutor:
        """Record the pool size and start the workers.

        Parameters
        ----------
        search : MinimumSearch
            Graph for the workers.
        workers : int
            Number of worker processes.

        Returns
        -------
        ProcessPoolExecutor
            Running workers.
        """
        self.workers.append(workers)
        return self.real_start(search, workers)


@pytest.mark.real
@pytest.mark.skipif(not Workspace.sta.is_file(), reason="OpenSTA unavailable")
@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
def test_background_thread_and_search_processes_agree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Characterize from a thread by default and reproduce the release with search processes."""
    project = Project.load(Workspace.examples / "programmable/programmable_project.json")
    probe = _SearchProbe()
    monkeypatch.setattr(route_measurement, "MinimumSearch", probe.build)
    monkeypatch.setattr(RouteMeasurement, "_reports", partialmethod(probe.check_reports))
    monkeypatch.setattr(SearchWorkers, "start", probe.start)
    with ThreadPoolExecutor(1) as background:
        serial = background.submit(Characterizer(project, jobs=2).generate, tmp_path / "s").result()
    forked = Characterizer(project, jobs=2, search_jobs=2).generate(tmp_path / "f")
    assert "searching minima serially" not in capsys.readouterr().out
    assert probe.workers == [2]
    assert probe.released == [True, True]
    files = sorted(p.relative_to(serial) for p in serial.rglob("*") if p.is_file())
    assert files == sorted(p.relative_to(forked) for p in forked.rglob("*") if p.is_file())
    for name in files:
        assert (serial / name).read_bytes() == (forked / name).read_bytes(), name
