"""Check the minimum-search workers against serial calls, failures and the serial fallback."""

import multiprocessing
import os
import signal
import sys
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any, cast

import pytest

from fabric_timing import Characterizer, Project
from fabric_timing.cli import main
from fabric_timing.programmable.minimum_search import Bounds, MinimumSearch, RegisterTimes
from fabric_timing.programmable.search_workers import Scope, SearchWorkers
from tests.support.search_stub import SumSearch
from tests.support.workspace import Workspace


class _Dying:
    """Terminate the worker process like an out-of-memory kill."""

    def evaluate(self, regs: Mapping[str, RegisterTimes], *, pins: list[str]) -> Bounds:
        """Kill the calling process.

        Parameters
        ----------
        regs : mapping
            Unused register clock times.
        pins : list of str
            Unused pins.

        Returns
        -------
        Bounds
            Never returns.
        """
        os.kill(os.getpid(), signal.SIGKILL)
        return {}


class _Counting:
    """Run queries in this process and record how many results were never collected."""

    def __init__(self) -> None:
        """Start with no outstanding queries."""
        self.outstanding = 0
        self.peak = 0

    def submit(self, fn: Callable[..., Bounds], /, *args: object) -> Future[Bounds]:
        """Evaluate at once but count the query until its result is read.

        Parameters
        ----------
        fn : callable
            Query function.
        *args : object
            Query arguments.

        Returns
        -------
        Future
            Finished future that releases its count when read.
        """
        future = _Tracked(self)
        future.set_result(fn(*args))
        self.outstanding += 1
        self.peak = max(self.peak, self.outstanding)
        return future


class _Tracked(Future[Bounds]):
    """Release one outstanding query of its pool when the result is read."""

    def __init__(self, pool: _Counting) -> None:
        """Remember the pool that counts this query.

        Parameters
        ----------
        pool : _Counting
            Pool recording outstanding queries.
        """
        super().__init__()
        self.pool = pool

    def result(self, timeout: float | None = None) -> Bounds:
        """Return the bound and release the count.

        Parameters
        ----------
        timeout : float or None, optional
            Unused, the result is already set.

        Returns
        -------
        Bounds
            Stored bound.
        """
        self.pool.outstanding -= 1
        return super().result(timeout)


def _fork_and_spawn() -> list[str]:
    """Report a platform with fork.

    Returns
    -------
    list of str
        Available start methods.
    """
    return ["fork", "spawn"]


def _spawn_only() -> list[str]:
    """Report a platform without fork.

    Returns
    -------
    list of str
        Available start methods.
    """
    return ["spawn"]


def _scopes() -> list[Scope]:
    """Describe two placement groups on one root and one group on another.

    Returns
    -------
    list
        Root, register seeds and the pins that use exactly that set.
    """
    return [
        ("north", ("n1",), ["a"]),
        ("north", ("n2",), ["bb"]),
        ("south", ("s1",), ["ccc"]),
    ]


def _registers() -> list[dict[str, RegisterTimes]]:
    """Give two clock transitions with distinct register times.

    Returns
    -------
    list
        Register clock times per transition.
    """
    return [
        {ff: (float(i + k), 0.0, 0.0, 0.0) for i, ff in enumerate(("n1", "n2", "s1"))}
        for k in (0, 10)
    ]


def _project() -> Project:
    """Load the sampled example without requiring OpenSTA.

    Returns
    -------
    Project
        Sampled project whose runner is never started.
    """
    cfg = Workspace.examples / "programmable/programmable_project.json"
    return Project.load(cfg, sta=Path(sys.executable))


@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
def test_workers_match_serial_search() -> None:
    """Merge every bound in root, group and transition order, as the serial search does."""
    search = cast(MinimumSearch, SumSearch())
    expected = SearchWorkers.serial(search, _scopes(), _registers())
    with SearchWorkers.start(search, 2) as pool:
        assert len(multiprocessing.active_children()) >= 2
        result = SearchWorkers.parallel(pool, 2, _scopes(), _registers())
    assert result == expected
    assert list(result) == ["north", "south"]
    assert [list(row) for row in result["north"]] == [[("a", "rise"), ("bb", "rise")]] * 2


@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
def test_lost_worker_fails() -> None:
    """Raise instead of waiting forever when a worker process dies."""
    with SearchWorkers.start(cast(MinimumSearch, _Dying()), 2) as pool:
        with pytest.raises(BrokenProcessPool):
            SearchWorkers.parallel(pool, 2, _scopes(), _registers())


def test_unsafe_fork_searches_serially(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Search in the calling process by default, from a thread, without fork and on macOS."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(multiprocessing, "get_all_start_methods", _fork_and_spawn)
    assert SearchWorkers.forkable(4, "typ")
    assert not SearchWorkers.forkable(1, "typ")
    assert capsys.readouterr().out == ""
    with ThreadPoolExecutor(1) as background:
        assert not background.submit(SearchWorkers.forkable, 4, "typ").result()
    assert "typ  searching minima serially: other threads are running" in capsys.readouterr().out
    monkeypatch.setattr(sys, "platform", "darwin")
    assert not SearchWorkers.forkable(4, "typ")
    assert "fork is unsafe on macOS" in capsys.readouterr().out
    monkeypatch.setattr(multiprocessing, "get_all_start_methods", _spawn_only)
    assert not SearchWorkers.forkable(4, "typ")
    assert "fork is unavailable" in capsys.readouterr().out


def test_search_jobs_are_validated() -> None:
    """Accept a separate search limit through Python and reject it below one."""
    assert Characterizer(_project(), jobs=2, search_jobs=3).search_jobs == 3
    assert Characterizer(_project()).search_jobs == 1
    with pytest.raises(ValueError, match="search_jobs must be positive"):
        Characterizer(_project(), search_jobs=0)


def test_cli_rejects_search_jobs_below_one(tmp_path: Path) -> None:
    """Report an invalid search limit through the CLI before any measurement."""
    cfg = Workspace.examples / "programmable/programmable_project.json"
    with pytest.raises(SystemExit):
        main([str(cfg), "--sta", sys.executable, "-o", str(tmp_path / "out"), "--search-jobs", "0"])


def test_pending_queries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep at most two queries per worker outstanding and still merge them all."""
    monkeypatch.setattr(SearchWorkers, "search", SumSearch())
    scopes: list[Scope] = [("north", (f"n{i}",), [f"p{i}"]) for i in range(20)]
    registers = [{f"n{i}": (float(i + k), 0.0, 0.0, 0.0) for i in range(20)} for k in (0, 10)]
    pool = _Counting()
    result = SearchWorkers.parallel(cast(Any, pool), 3, scopes, registers)
    assert result == SearchWorkers.serial(cast(MinimumSearch, SumSearch()), scopes, registers)
    assert pool.peak == 3 * SearchWorkers.queries_per_worker
    assert pool.outstanding == 0
