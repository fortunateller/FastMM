"""Closed-disc candidates with exact geometric distance and (distance,eid) ties.

`knn_only` is retained as a public strategy name but CERTIFIES the MBR-nearest
seed by an expanded intersection. Fixed nearest(k*3) is not exact geometry KNN.
`region='square'` is an explicit exact line/square diagnostic, never the default.
"""
from dataclasses import dataclass
import operator
import time

import numpy as np
import shapely

from .project import project_points_to_lines


@dataclass(frozen=True, slots=True)
class Candidate:
    point_id: int
    eid: int
    proj_x: float
    proj_y: float
    offset: float
    dist: float
    edge_index: int = -1
    source_index: int = -1
    target_index: int = -1
    graph_version: str = ''

    @property
    def obs_index(self): return self.point_id
    @property
    def distance_m(self): return self.dist
    @property
    def offset_m(self): return self.offset
    @property
    def x(self): return self.proj_x
    @property
    def y(self): return self.proj_y


def _validate(index, network, xs, ys, radius, k, strategy, region):
    index.validate(network)
    if not np.isfinite(radius) or radius < 0:
        raise ValueError('radius must be finite and nonnegative')
    if k is not None:
        if isinstance(k, bool) or operator.index(k) < 1:
            raise ValueError('k must be positive or None (all)')
    if strategy not in {'bbox_then_knn', 'knn_only', 'bruteforce'}:
        raise ValueError('unknown strategy')
    if region not in {'circle', 'square'}:
        raise ValueError('region must be circle/square')
    if xs.ndim != 1 or xs.shape != ys.shape or not np.isfinite(xs).all() or not np.isfinite(ys).all():
        raise ValueError('coordinates must be finite equally sized 1-D arrays')
    if not np.isfinite(np.r_[xs-radius, xs+radius, ys-radius, ys+radius]).all():
        raise ValueError('query bounds overflow')


def _retrieve(index, x, y, radius, k, strategy, region):
    if strategy == 'bruteforce':
        return np.arange(index.n_edges, dtype=np.int64)
    bound = radius
    if strategy == 'knn_only' and k is not None and region == 'circle' and index.n_edges:
        seed = np.fromiter(index.index.nearest((x,y,x,y), num_results=min(k*3, index.n_edges)), dtype=np.int64)
        distances = shapely.distance(shapely.Point(x,y), index.geometry[seed])
        inside = distances[distances <= radius]
        if len(inside) >= k:
            bound = min(radius, float(np.partition(inside, k-1)[k-1]))
    # Outward rounding prevents an arithmetic bbox from excluding a boundary hit.
    box = (np.nextafter(x-bound, -np.inf), np.nextafter(y-bound, -np.inf),
           np.nextafter(x+bound, np.inf), np.nextafter(y+bound, np.inf))
    return np.fromiter(index.index.intersection(box), dtype=np.int64)


def search_candidates_batch(index, network, xs, ys, *, radius=300.0, k=8,
                            strategy='bbox_then_knn', region='circle', chunk_size=1024,
                            timings=None):
    xs, ys = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    _validate(index, network, xs, ys, radius, k, strategy, region)
    chunk_size = operator.index(chunk_size)
    if chunk_size < 1: raise ValueError('chunk_size must be positive')
    layers = [[] for _ in xs]
    stats = dict(rtree_s=0., filter_s=0., project_s=0., rank_s=0., materialize_s=0., coarse_count=0, exact_count=0)
    for lo in range(0, len(xs), chunk_size):
        hi = min(lo+chunk_size, len(xs))
        t = time.perf_counter()
        choices = [_retrieve(index, xs[i], ys[i], radius, k, strategy, region) for i in range(lo,hi)]
        sizes = np.fromiter((len(c) for c in choices), dtype=np.int64)
        rows = np.repeat(np.arange(lo,hi), sizes)
        slots = np.concatenate(choices) if choices else np.empty(0, dtype=np.int64)
        stats['rtree_s'] += time.perf_counter()-t
        stats['coarse_count'] += len(slots)
        if not len(slots): continue
        t = time.perf_counter()
        points = shapely.points(xs[rows], ys[rows])
        distances = shapely.distance(points, index.geometry[slots])
        if region == 'circle':
            mask = distances <= radius
        else:
            mask = shapely.intersects(index.geometry[slots], shapely.box(xs[rows]-radius, ys[rows]-radius,
                                                                          xs[rows]+radius, ys[rows]+radius))
        rows, slots, distances = rows[mask], slots[mask], distances[mask]
        stats['filter_s'] += time.perf_counter()-t
        stats['exact_count'] += len(slots)
        if not len(slots): continue
        t = time.perf_counter()
        order = np.lexsort((index.idx_to_eid[slots], distances, rows))
        rows, slots, distances = rows[order], slots[order], distances[order]
        first = np.r_[True, rows[1:] != rows[:-1]]
        rank = np.arange(len(rows))-np.maximum.accumulate(np.where(first, np.arange(len(rows)), 0))
        keep = np.ones(len(rows), dtype=bool) if k is None else rank < k
        rows, slots, distances = rows[keep], slots[keep], distances[keep]
        stats['rank_s'] += time.perf_counter()-t
        t = time.perf_counter()
        projection = project_points_to_lines(xs[rows], ys[rows], index.geometry[slots])
        if not projection.valid.all(): raise ValueError('invalid indexed projection')
        lengths = shapely.length(index.geometry[slots])
        if np.any(projection.offset < 0) or np.any(projection.offset > lengths+1e-9):
            raise ValueError('invalid linear reference offset')
        stats['project_s'] += time.perf_counter()-t
        t = time.perf_counter()
        for j, (row, slot) in enumerate(zip(rows, slots)):
            eid = int(index.idx_to_eid[slot])
            edge = network.edges[eid]
            layers[row].append(Candidate(int(row), eid, float(projection.proj_x[j]), float(projection.proj_y[j]),
                                         float(projection.offset[j]), float(distances[j]), int(slot),
                                         network.node_id_to_index.get(edge.source, -1),
                                         network.node_id_to_index.get(edge.target, -1),
                                         index.signature['graph_version'] or index.signature['geometry_order']))
        stats['materialize_s'] += time.perf_counter()-t
    if timings is not None: timings.update(stats)
    return layers


def search_candidates(index, network, x, y, *, radius=300.0, k=8,
                      strategy='bbox_then_knn', region='circle', timings=None):
    return search_candidates_batch(index, network, [x], [y], radius=radius, k=k,
                                   strategy=strategy, region=region, timings=timings)[0]
