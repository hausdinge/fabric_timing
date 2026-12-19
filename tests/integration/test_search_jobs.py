"""Check that the minimum-search processes change neither the release nor the API."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import pytest

from fabric_timing import Characterizer, Project
from fabric_timing.programmable.minimum_search import MinimumSearch
from fabric_timing.programmable.search_workers import SearchWorkers
from tests.support.workspace import Workspace


class _Starts:
    """Count worker pool starts and delegate to the real start."""

    def __init__(self) -> None:
        """Keep the real start and its call sizes."""
        self.real = SearchWorkers.start
        self.workers: list[int] = []

    def __call__(self, search: MinimumSearch, workers: int) -> ProcessPoolExecutor:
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
        return self.real(search, workers)


@pytest.mark.real
@pytest.mark.skipif(not Workspace.sta.is_file(), reason="OpenSTA unavailable")
@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
def test_background_thread_and_search_processes_agree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Characterize from a thread by default and reproduce the release with search processes."""
    project = Project.load(Workspace.examples / "programmable/programmable_project.json")
    starts = _Starts()
    monkeypatch.setattr(SearchWorkers, "start", starts)
    with ThreadPoolExecutor(1) as background:
        serial = background.submit(Characterizer(project, jobs=2).generate, tmp_path / "s").result()
    forked = Characterizer(project, jobs=2, search_jobs=2).generate(tmp_path / "f")
    assert "searching minima serially" not in capsys.readouterr().out
    assert starts.workers == [2]
    files = sorted(p.relative_to(serial) for p in serial.rglob("*") if p.is_file())
    assert files == sorted(p.relative_to(forked) for p in forked.rglob("*") if p.is_file())
    for name in files:
        assert (serial / name).read_bytes() == (forked / name).read_bytes(), name
