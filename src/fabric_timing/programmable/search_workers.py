"""Bound minimum paths serially or in forked processes that share one search graph."""

import gc
import multiprocessing
import signal
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, ProcessPoolExecutor
from multiprocessing.process import BaseProcess
from typing import ClassVar, TypeAlias

from fabric_timing.programmable.minimum_search import Bounds, MinimumSearch, RegisterClocks

# Clock root, register seeds and the pins that use exactly that set.
Scope: TypeAlias = tuple[str, tuple[str, ...], list[str]]


class SearchWorkers:
    """Run minimum searches in worker processes that inherit one graph through fork."""

    search: ClassVar[MinimumSearch | None] = None
    # Queries in flight per worker, enough to keep each busy while the oldest result merges.
    queries_per_worker: ClassVar[int] = 2
    # Seconds terminated workers get to exit before they are killed.
    stop_seconds: ClassVar[float] = 5.0

    @staticmethod
    def unsupported() -> str:
        """Explain why this platform cannot fork search workers.

        Returns
        -------
        str
            Reason, or an empty string if the platform supports fork.
        """
        if "fork" not in multiprocessing.get_all_start_methods():
            return "fork is unavailable on this platform"
        if sys.platform == "darwin":
            return "fork is unsafe on macOS"
        return ""

    @staticmethod
    def unsafe() -> str:
        """Explain why forking from the calling thread is unsafe.

        Returns
        -------
        str
            Reason, or an empty string if fork is available and no other thread runs.
        """
        if multiprocessing.current_process().daemon:
            return "daemon processes cannot start worker processes"
        if reason := SearchWorkers.unsupported():
            return reason
        if threading.active_count() > 1:
            return "other threads are running"
        return ""

    @staticmethod
    def forkable(workers: int, label: str) -> bool:
        """Decide whether to fork the requested workers or search in the calling process.

        Parameters
        ----------
        workers : int
            Requested number of worker processes.
        label : str
            Prefix of the progress line printed when the search stays serial.

        Returns
        -------
        bool
            True if more than one worker is requested and fork is safe.
        """
        if workers <= 1:
            return False
        if reason := SearchWorkers.unsafe():
            print(f"{label}  searching minima serially: {reason}", flush=True)
            return False
        return True

    @staticmethod
    def start(search: MinimumSearch, workers: int) -> ProcessPoolExecutor:
        """Fork workers holding the graph before the caller starts any thread.

        Parameters
        ----------
        search : MinimumSearch
            Graph built once in the calling process.
        workers : int
            Number of worker processes.

        Returns
        -------
        ProcessPoolExecutor
            Running workers. A worker that dies fails every pending query.
        """
        if reason := SearchWorkers.unsafe():
            raise RuntimeError(f"Cannot fork search workers: {reason}")
        before = set(multiprocessing.active_children())
        collect = gc.isenabled()
        # No collection may write to the inherited graph before each worker freezes it.
        gc.disable()
        SearchWorkers.search = search
        try:
            pool = ProcessPoolExecutor(
                workers,
                mp_context=multiprocessing.get_context("fork"),
                initializer=SearchWorkers._freeze,
                initargs=(collect,),
            )
            try:
                # With fork, the first task starts every worker, before the pool's own thread.
                pool.submit(SearchWorkers._ready).result()
            except BaseException:
                SearchWorkers._stop(pool, before)
                raise
        finally:
            SearchWorkers.search = None
            if collect:
                gc.enable()
        return pool

    @staticmethod
    def _freeze(collect: bool) -> None:
        """Keep this worker's collector off the inherited graph to preserve shared pages.

        Parameters
        ----------
        collect : bool
            Whether the parent process had automatic collection enabled.
        """
        # An inherited ignored SIGTERM would block pool shutdown after a worker crash.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        gc.freeze()
        if collect:
            gc.enable()

    @staticmethod
    def _ready() -> None:
        """Do nothing, so that a first task starts all forked workers."""

    @staticmethod
    def _stop(pool: ProcessPoolExecutor, before: set[BaseProcess]) -> None:
        """Shut down a pool whose startup failed, including workers it left running.

        Parameters
        ----------
        pool : ProcessPoolExecutor
            Pool to discard.
        before : set
            Child processes that existed before the pool started.
        """
        pool.shutdown(wait=False, cancel_futures=True)
        started = set(multiprocessing.active_children()) - before
        for child in started:
            child.terminate()
        # A worker may inherit an ignored SIGTERM, so wait a bounded time, then kill it.
        deadline = time.monotonic() + SearchWorkers.stop_seconds
        for child in started:
            child.join(max(0.0, deadline - time.monotonic()))
            if child.is_alive():
                child.kill()
                child.join()

    @staticmethod
    def evaluate(regs: RegisterClocks, pins: list[str]) -> Bounds:
        """Bound one clock group at one clock transition in a worker.

        Parameters
        ----------
        regs : dict
            Clock arrival and slew of every register in the group.
        pins : list of str
            Programmable pins reaching the group.

        Returns
        -------
        Bounds
            Hold and minimum launch witnesses for the group.
        """
        if SearchWorkers.search is None:
            raise RuntimeError("No search graph in this process")
        return SearchWorkers.search.evaluate(regs, pins=pins)

    @staticmethod
    def serial(
        search: MinimumSearch, scopes: list[Scope], registers: list[RegisterClocks]
    ) -> dict[str, list[Bounds]]:
        """Trace minimum paths for each reachable root and placement scope in this process.

        Parameters
        ----------
        search : MinimumSearch
            Graph of the corner.
        scopes : list
            Root, register seeds and the pins that use exactly that set.
        registers : list
            Measured arrival and slew pairs by clock transition.

        Returns
        -------
        dict
            Per-source bounds in clock order.
        """
        # Restrict only the seeds. All physical receiver loads and all
        # data arcs, including shortcuts omitted from samples, still apply.
        results: dict[str, list[Bounds]] = {}
        for root, group, targets in scopes:
            rows = results.setdefault(root, [{} for _ in registers])
            for row, sample in zip(rows, registers, strict=True):
                row.update(search.evaluate({ff: sample[ff] for ff in group}, pins=targets))
        return results

    @staticmethod
    def parallel(
        pool: ProcessPoolExecutor,
        workers: int,
        scopes: list[Scope],
        registers: list[RegisterClocks],
    ) -> dict[str, list[Bounds]]:
        """Trace the same bounds as `serial` in worker processes.

        Parameters
        ----------
        pool : ProcessPoolExecutor
            Workers holding the shared graph.
        workers : int
            Number of workers in the pool.
        scopes : list
            Root, register seeds and the pins that use exactly that set.
        registers : list
            Measured arrival and slew pairs by clock transition.

        Returns
        -------
        dict
            Per-source bounds in clock order.
        """
        results: dict[str, list[Bounds]] = {}
        pending: deque[tuple[Bounds, Future[Bounds]]] = deque()
        for root, group, targets in scopes:
            rows = results.setdefault(root, [{} for _ in registers])
            for row, sample in zip(rows, registers, strict=True):
                if len(pending) >= SearchWorkers.queries_per_worker * workers:
                    done, job = pending.popleft()
                    done.update(job.result())
                regs = {ff: sample[ff] for ff in group}
                pending.append((row, pool.submit(SearchWorkers.evaluate, regs, targets)))
        # Merge in submission order, which is the order of the serial search.
        while pending:
            done, job = pending.popleft()
            done.update(job.result())
        return results
