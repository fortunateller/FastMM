"""Heap SSSP on immutable, positive-weight CSR; edge indices are CSR slots."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import heapq
import multiprocessing as mp
from numbers import Integral, Real
from pathlib import Path
import tempfile
import time
from typing import Iterator

import numpy as np

from ..network.graph_builder import CSRGraph, load_csr, save_csr


@dataclass(slots=True)
class SSSPResult:
    source_idx: int
    dist: np.ndarray
    pred_node: np.ndarray
    pred_edge: np.ndarray
    n_visited: int
    n_popped: int
    n_relaxed: int
    elapsed_s: float


def _delta(delta):
    if delta is not None and (isinstance(delta, (bool, np.bool_)) or
            not isinstance(delta, Real) or not np.isfinite(delta) or delta < 0):
        raise ValueError("delta must be finite, nonnegative metres, or None")
    return float(delta) if delta is not None else float("inf")


def dijkstra_sssp(graph: CSRGraph, source_idx: int, *,
                  delta: float | None = None, return_pred: bool = True) -> SSSPResult:
    """Exact single-source distances for d<=delta (metres), otherwise inf.

    CSRGraph construction already rejects nonpositive/nonfinite weights and
    freezes the arrays; do not rescan all E weights for each bounded search.
    pred_edge stores CSR slots, never external eids. With return_pred=False
    both predecessor arrays are empty int64 arrays. Equal paths keep the first
    strict improvement (heap distance/node-index and stable CSR edge order).
    """
    start = time.perf_counter()
    if not isinstance(graph, CSRGraph):
        raise TypeError("graph must be validated CSRGraph")
    if not isinstance(source_idx, Integral) or isinstance(source_idx, (bool, np.bool_)):
        raise ValueError("source_idx must be an integer CSR row")
    if not 0 <= source_idx < graph.n_nodes:
        raise KeyError(source_idx)
    if not isinstance(return_pred, (bool, np.bool_)):
        raise ValueError("return_pred must be bool")
    limit = _delta(delta)
    source_idx = int(source_idx)
    dist = np.full(graph.n_nodes, np.inf, dtype=np.float64)
    pred_node = np.full(graph.n_nodes if return_pred else 0, -1, dtype=np.int64)
    pred_edge = np.full(graph.n_nodes if return_pred else 0, -1, dtype=np.int64)
    dist[source_idx] = 0.0
    queue = [(0.0, source_idx)]
    pop, push = heapq.heappop, heapq.heappush
    index, targets, weights = graph.index, graph.targets, graph.weights
    visited = popped = relaxed = 0
    while queue:
        d, u = pop(queue)
        popped += 1
        if d > limit:
            # Heap minimum exceeds delta: every remaining distance is larger,
            # so break is sound. The insertion guard normally avoids this case.
            break
        if d > dist[u]:
            continue  # lazy deletion; stale entries still count as popped
        visited += 1
        for edge in range(int(index[u]), int(index[u + 1])):
            v = int(targets[edge])
            candidate = d + float(weights[edge])
            # Strict IEEE comparison: equality is included; no radius inflation.
            if candidate <= limit and candidate < dist[v]:
                dist[v] = candidate
                if return_pred:
                    pred_node[v], pred_edge[v] = u, edge
                push(queue, (candidate, v))
                relaxed += 1
    return SSSPResult(source_idx, dist, pred_node, pred_edge, visited, popped,
                      relaxed, time.perf_counter() - start)


_WORKER_GRAPH = None


def _init_worker(path):
    global _WORKER_GRAPH
    _WORKER_GRAPH = load_csr(path)


def _worker(task):
    source, delta = task
    return dijkstra_sssp(_WORKER_GRAPH, source, delta=delta)


def dijkstra_all_sources(graph: CSRGraph, *, delta: float | None = None,
                         sources: np.ndarray | None = None,
                         progress: bool = True, n_jobs: int = 1) -> Iterator[SSSPResult]:
    """Yield in source order; at most n_jobs pending results, never all V trees.

    Spawn workers load one temporary validated CSR cache each (O(E+V) memory
    per worker). Tasks contain only source/delta, not graph arrays. Results are
    transferred through IPC; parent/worker copies and startup cost mean parallel
    speedup is workload dependent. Closing the iterator shuts down workers and
    removes its own temporary cache, including on exceptions.
    """
    _delta(delta)
    if not isinstance(graph, CSRGraph):
        raise TypeError("graph must be CSRGraph")
    if not isinstance(n_jobs, Integral) or isinstance(n_jobs, (bool, np.bool_)) or n_jobs < 1:
        raise ValueError("n_jobs must be a positive integer")
    if sources is None:
        sources = np.arange(graph.n_nodes, dtype=np.int64)
    else:
        sources = np.asarray(sources)
        if sources.ndim != 1 or sources.dtype.kind not in "iu" or np.any(sources >= graph.n_nodes) or np.any(sources < 0):
            raise ValueError("sources must be a 1D array of valid CSR rows")
    count, started, last = len(sources), time.perf_counter(), -1

    def report(done):
        nonlocal last
        bucket = int(done * 20 / count) if count else 20
        if progress and bucket > last:
            elapsed = time.perf_counter() - started
            print(f"Dijkstra {done}/{count} ({100*done/count:.1f}%), "
                  f"elapsed={elapsed:.3f}s, ETA={elapsed*(count-done)/done:.3f}s", flush=True)
            last = bucket

    if n_jobs == 1:
        for done, source in enumerate(sources, 1):
            result = dijkstra_sssp(graph, int(source), delta=delta)
            report(done)
            yield result
    elif count:
        with tempfile.TemporaryDirectory(prefix="bishe-dijkstra-") as directory:
            cache = str(Path(directory) / "graph.npz")
            save_csr(graph, cache)
            with ProcessPoolExecutor(max_workers=int(n_jobs), mp_context=mp.get_context("spawn"),
                                     initializer=_init_worker, initargs=(cache,)) as executor:
                pending = {}
                submitted = 0
                for done in range(count):
                    while submitted < min(count, done + n_jobs):
                        pending[submitted] = executor.submit(_worker, (int(sources[submitted]), delta))
                        submitted += 1
                    result = pending.pop(done).result()
                    report(done + 1)
                    yield result
