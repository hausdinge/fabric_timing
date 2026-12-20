"""Bound minimum paths serially or in forked processes that share one search graph."""

import gc
import multiprocessing
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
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
    # Bound the wait if a peer dies before reaching the startup barrier.
    startup_seconds: ClassVar[float] = 30.0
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
        context = multiprocessing.get_context("fork")
        ready = context.Barrier(workers, timeout=SearchWorkers.startup_seconds)
        collect = gc.isenabled()
        pool = ProcessPoolExecutor(
            workers,
            mp_context=context,
            initializer=SearchWorkers._initialize,
            initargs=(collect, ready),
        )
        before = set(multiprocessing.active_children())
        # The first submit forks all workers. Keep the collector off the shared
        # graph until the children have frozen it, then drop the parent's binding.
        gc.disable()
        SearchWorkers.search = search
        try:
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
    def _initialize(collect: bool, ready: threading.Barrier) -> None:
        """Wait for every worker to accept termination before running even the first task.

        Parameters
        ----------
        collect : bool
            Whether the caller has automatic collection enabled.
        ready : threading.Barrier
            Interprocess barrier shared by this pool's workers.
        """
        SearchWorkers._freeze(collect)
        # On a crash the executor sends SIGTERM only once. A slow sibling
        # must have restored its handler before another can take a task.
        ready.wait()

    @staticmethod
    def _freeze(collect: bool) -> None:
        """Restore worker signal handling and keep the inherited graph on shared pages.

        Parameters
        ----------
        collect : bool
            Whether the parent process had automatic collection enabled.
        """
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if hasattr(signal, "pthread_sigmask"):
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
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
    def _queries(
        scopes: list[Scope], registers: list[RegisterClocks], results: dict[str, list[Bounds]]
    ) -> Iterator[tuple[Bounds, RegisterClocks, list[str]]]:
        """Build one query at a time in the same order for both execution modes.

        Parameters
        ----------
        scopes : list
            Clock roots, eligible registers and target pins.
        registers : list
            Register times at each clock slew.
        results : dict
            Destination rows shared by groups on the same clock root.

        Yields
        ------
        tuple
            Destination row, register seeds and pins for one search.
        """
        for root, group, targets in scopes:
            if root not in results:
                results[root] = [{} for _ in registers]
            for row, sample in zip(results[root], registers, strict=True):
                # Only restrict the seeds. All receiver loads and unsampled arcs still apply.
                yield row, {ff: sample[ff] for ff in group}, targets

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
        results: dict[str, list[Bounds]] = {}
        for row, seeds, targets in SearchWorkers._queries(scopes, registers, results):
            row.update(search.evaluate(seeds, pins=targets))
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
        limit = SearchWorkers.queries_per_worker * workers
        for row, seeds, targets in SearchWorkers._queries(scopes, registers, results):
            pending.append((row, pool.submit(SearchWorkers.evaluate, seeds, targets)))
            if len(pending) >= limit:
                done, job = pending.popleft()
                done.update(job.result())
        # Drain the final batch in submission order to preserve register tie breaking.
        for row, job in pending:
            row.update(job.result())
        return results
