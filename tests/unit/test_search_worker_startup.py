"""Check startup failures, cleanup and the caller state of forked minimum-search workers."""

import errno
import functools
import gc
import multiprocessing
import os
import signal
import threading
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import cast

import pytest

from fabric_timing.programmable.minimum_search import MinimumSearch
from fabric_timing.programmable.search_workers import SearchWorkers
from tests.support.search_stub import SumSearch


class _CallerOnly:
    """Record calls of a gc function made by the test process and forward them."""

    def __init__(self, real: Callable[[], None], name: str, calls: list[str]) -> None:
        """Wrap one gc function.

        Parameters
        ----------
        real : callable
            Original gc function.
        name : str
            Name recorded for each call.
        calls : list of str
            Calls made by the test process.
        """
        self.real = real
        self.name = name
        self.calls = calls
        self.caller = os.getpid()

    def __call__(self) -> None:
        """Record the call if the test process makes it, then run the original."""
        if os.getpid() == self.caller:
            self.calls.append(self.name)
        self.real()


class _SpawnOnce:
    """Fork the first worker normally and fail every further fork."""

    def __init__(self) -> None:
        """Keep the original method and count its calls."""
        # Private CPython method that forks one worker, absent from the type stubs.
        self.real: Callable[[ProcessPoolExecutor], None] = getattr(
            ProcessPoolExecutor, "_spawn_process"
        )
        self.count = 0

    def __get__(self, pool: ProcessPoolExecutor, owner: type | None = None) -> Callable[[], None]:
        """Bind the replacement to a pool.

        Parameters
        ----------
        pool : ProcessPoolExecutor
            Pool starting its workers.
        owner : type or None, optional
            Unused owner class.

        Returns
        -------
        callable
            Spawn method of this pool.
        """
        return functools.partial(self.spawn, pool)

    def spawn(self, pool: ProcessPoolExecutor) -> None:
        """Fork one worker, or fail like an exhausted process table.

        Parameters
        ----------
        pool : ProcessPoolExecutor
            Pool starting its workers.
        """
        self.count += 1
        if self.count > 1:
            raise OSError(errno.EAGAIN, "fork failed")
        self.real(pool)


def _exit_worker() -> None:
    """End a worker process during startup like a crash."""
    os._exit(1)


def _fail_init(collect: bool) -> None:
    """Fail every worker's initializer.

    Parameters
    ----------
    collect : bool
        Unused collection flag.
    """
    raise OSError("worker setup failed")


def _daemon_decision() -> tuple[str, bool]:
    """Decide on forking search workers from inside a pool worker.

    Returns
    -------
    tuple
        Reason against forking and whether four workers would be forked.
    """
    return SearchWorkers.unsafe(), SearchWorkers.forkable(4, "typ")


def _crash_while_ignoring_term(during_search: bool) -> None:
    """Crash one of three workers while ignoring SIGTERM, then exit 0 once the pool stopped.

    Parameters
    ----------
    during_search : bool
        Crash a worker in an active search instead of during startup.
    """
    os.setpgid(0, 0)  # the test can kill this process with its workers if the pool hangs
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    search = cast(MinimumSearch, SumSearch())
    if not during_search:
        SearchWorkers._ready = staticmethod(_exit_worker)  # type: ignore[method-assign]
        with pytest.raises(BrokenProcessPool):
            SearchWorkers.start(search, 3)
    else:
        with SearchWorkers.start(search, 3) as pool:
            with pytest.raises(BrokenProcessPool):
                pool.submit(_exit_worker).result()
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    assert multiprocessing.active_children() == []
    os._exit(0)


def _gc_state() -> tuple[int, bool]:
    """Report the collector state of the calling process.

    Returns
    -------
    tuple
        Number of frozen objects and whether automatic collection is on.
    """
    return gc.get_freeze_count(), gc.isenabled()


@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
def test_fork_after_thread_fails() -> None:
    """Refuse to fork workers directly while another thread runs."""
    release = threading.Event()
    thread = threading.Thread(target=release.wait)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="other threads are running"):
            SearchWorkers.start(cast(MinimumSearch, SumSearch()), 1)
    finally:
        release.set()
        thread.join()


@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
@pytest.mark.parametrize(("name", "failure"), [("_ready", _exit_worker), ("_freeze", _fail_init)])
def test_failed_startup_leaves_no_worker(
    monkeypatch: pytest.MonkeyPatch, name: str, failure: Callable[..., None]
) -> None:
    """Terminate every started worker if one of them fails during startup."""
    monkeypatch.setattr(SearchWorkers, name, staticmethod(failure))
    before = set(multiprocessing.active_children())
    with pytest.raises(BrokenProcessPool):
        SearchWorkers.start(cast(MinimumSearch, SumSearch()), 3)
    assert set(multiprocessing.active_children()) == before
    assert SearchWorkers.search is None


def test_daemon_process_searches_serially() -> None:
    """Search serially inside a pool worker, which may not start processes of its own."""
    with multiprocessing.get_context("spawn").Pool(1) as pool:
        reason, forked = pool.apply(_daemon_decision)
    assert reason == "daemon processes cannot start worker processes"
    assert not forked


@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
@pytest.mark.parametrize("collect", [True, False])
def test_caller_gc_state_is_kept(monkeypatch: pytest.MonkeyPatch, collect: bool) -> None:
    """Never freeze or unfreeze in the caller and restore its collection setting."""
    calls: list[str] = []
    for name in ("freeze", "unfreeze"):
        monkeypatch.setattr(gc, name, _CallerOnly(getattr(gc, name), name, calls))
    if not collect:
        gc.disable()
    try:
        with SearchWorkers.start(cast(MinimumSearch, SumSearch()), 1) as pool:
            worker_frozen, worker_collect = pool.submit(_gc_state).result()
        assert calls == []
        assert gc.isenabled() == collect
        assert worker_frozen > 0
        assert worker_collect == collect
    finally:
        gc.enable()


@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
@pytest.mark.parametrize("ignore_term", [False, True])
def test_failed_fork_leaves_no_worker(monkeypatch: pytest.MonkeyPatch, ignore_term: bool) -> None:
    """Stop the forked workers if a later fork fails, also workers that ignore SIGTERM."""
    monkeypatch.setattr(ProcessPoolExecutor, "_spawn_process", _SpawnOnce())
    monkeypatch.setattr(SearchWorkers, "stop_seconds", 0.5)
    before = set(multiprocessing.active_children())
    handler = signal.getsignal(signal.SIGTERM)
    if ignore_term:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        with pytest.raises(OSError, match="fork failed"):
            SearchWorkers.start(cast(MinimumSearch, SumSearch()), 3)
    finally:
        signal.signal(signal.SIGTERM, handler)
    assert set(multiprocessing.active_children()) == before
    assert SearchWorkers.search is None


@pytest.mark.skipif(bool(SearchWorkers.unsupported()), reason="search processes need fork")
@pytest.mark.parametrize("during_search", [False, True])
def test_worker_crash_with_ignored_term_stops(during_search: bool) -> None:
    """Stop the pool after a worker crash even if the caller ignores SIGTERM."""
    limit = 20.0  # seconds, far above the ~20 ms a working shutdown takes
    child = multiprocessing.get_context("fork").Process(
        target=_crash_while_ignoring_term, args=(during_search,)
    )
    child.start()
    child.join(limit)
    if child.is_alive():
        assert child.pid is not None
        os.killpg(child.pid, signal.SIGKILL)
        child.join()
        pytest.fail(f"pool still running {limit} s after a worker crash")
    assert child.exitcode == 0
