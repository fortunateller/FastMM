"""Batch distance routing and deferred paths for RouteQueryStrategy.

Online searches settle all requested targets of one source at once. Only small
OD distance/first/last-node tuples are cached (8192 entries); paths are traced
only during CPC. UBODT queries use the W8 vectorized source-local lookup.
"""
from collections import OrderedDict, Counter
from dataclasses import dataclass
import heapq
import math
import numpy as np
from ..precompute.query import UBStatus, lookup_ub, lookup_ub_batch, reconstruct_route
from ..errors import IntegrityError


@dataclass
class BatchRoutes:
    distance: np.ndarray
    kind: np.ndarray
    status: np.ndarray
    next_node: np.ndarray
    prev_node: np.ndarray


def state(strategy):
    if not hasattr(strategy, '_distance_cache'):
        strategy._distance_cache = OrderedDict()
        strategy.counters = Counter()
    return strategy.counters


def online(strategy, source, targets, *, path=False):
    """Exact target-stopped CSR Dijkstra; strict improvement, stable heap ties.

    Infinity is emitted only for targets left unsettled after heap exhaustion.
    Predecessor dictionaries are local; no O(V) tree is retained in the LRU.
    """
    counters = state(strategy)
    counters['dijkstra_calls'] += 1
    if path: counters['path_searches'] += 1
    g = strategy.graph
    wanted = set(map(int, targets))
    distances, first, parent, settled = {source: 0.}, {source: -1}, {}, {}
    queue = [(0., source)]
    while queue and wanted:
        d, u = heapq.heappop(queue)
        if d != distances[u]: continue
        counters['dijkstra_settled'] += 1
        if u in wanted:
            wanted.remove(u)
            settled[u] = (d, first[u], parent[u][0] if u != source else -1)
        if not wanted: break
        for e in range(int(g.index[u]), int(g.index[u+1])):
            v = int(g.targets[e]); candidate = d + float(g.weights[e])
            if candidate < distances.get(v, math.inf):
                distances[v] = candidate
                first[v] = v if u == source else first[u]
                parent[v] = (u, e)
                heapq.heappush(queue, (candidate, v))
    if path:
        target = int(targets[0])
        if target not in settled: return None
        edges, current = [], target
        while current != source:
            current, edge = parent[current]
            edges.append(edge)
        edges.reverse()
        return tuple(edges)
    return {int(t): settled.get(int(t), (math.inf, -1, -1)) for t in targets}


def _table_metadata(store, sources, targets):
    # Called only for actual HIT keys; vectorized interval search, no k^2 loop.
    ptr = store.columns['source_ptr']
    lo, hi = ptr[sources].astype(np.int64), ptr[sources+1].astype(np.int64)
    while True:
        active = np.flatnonzero(lo < hi)
        if not len(active): break
        mid = (lo[active]+hi[active])//2
        smaller = store.columns['target'][mid] < targets[active]
        lo[active[smaller]] = mid[smaller]+1
        hi[active[~smaller]] = mid[~smaller]
    return store.columns['next_n'][lo], store.columns['prev_n'][lo]


def query_batch(strategy, sources, targets):
    """External node IDs -> exact/estimated/absent arrays; no paths built."""
    counters = state(strategy)
    a, b = np.asarray(sources), np.asarray(targets)
    if a.ndim != 1 or a.shape != b.shape or a.dtype.kind not in 'iu' or b.dtype.kind not in 'iu':
        raise ValueError('equally sized integer node arrays required')
    s = strategy.graph.node_indices(a); t = strategy.graph.node_indices(b)
    n = len(s)
    distances = np.full(n, np.inf)
    kinds = np.full(n, 'UNREACHABLE', dtype='<U16')
    status = np.zeros(n, dtype=np.uint8)
    nxt, prev = np.full(n, -1, dtype=np.int64), np.full(n, -1, dtype=np.int64)
    counters['node_queries'] += n
    self_mask = s == t
    distances[self_mask], kinds[self_mask] = 0., 'EXACT'
    if strategy.name != 'M4':
        batch = lookup_ub_batch(strategy.ubodt, s, t)
        status[:] = batch.status
        counters['ubodt_queries'] += n
        counters['ubodt_hits'] += int(np.count_nonzero(status == UBStatus.HIT))
        counters['ubodt_self'] += int(np.count_nonzero(status == UBStatus.SELF))
        counters['ubodt_misses'] += int(np.count_nonzero(status == UBStatus.MISS))
        counters['out_of_scope'] += int(np.count_nonzero(status == UBStatus.OUT_OF_SCOPE))
        exact = (status == UBStatus.HIT) | (status == UBStatus.SELF)
        distances[exact], kinds[exact] = batch.distance_m[exact], 'EXACT'
        kinds[status == UBStatus.OUT_OF_SCOPE] = 'OUT_OF_SCOPE'
        hits = status == UBStatus.HIT
        if np.any(hits) and strategy.model_profile == 'paper_ratio':
            nn, pp = _table_metadata(strategy.ubodt, s[hits], t[hits])
            nxt[hits], prev[hits] = strategy.graph.node_ids[nn], strategy.graph.node_ids[pp]
        missing = status == UBStatus.MISS
        if strategy.name in {'M2', 'M3'}:
            # FMM section 7: delta estimates suppress implausibly long pairs
            # while close correct pairs usually HIT. This is a heuristic, not
            # a guarantee of preserving the optimal path. M2 must re-decode.
            distances[missing], kinds[missing] = strategy.delta, 'ESTIMATE'
            missing = np.zeros(n, dtype=bool)
    else:
        missing = ~self_mask
    # One search per unique source of uncached OD keys. Loops are over routing
    # groups, never the dense candidate matrix; UBODT itself remains batched.
    positions = np.flatnonzero(missing)
    cache = strategy._distance_cache
    pending = []
    for i in positions:
        key = (int(s[i]), int(t[i]))
        if key in cache:
            distances[i], nn, pp = cache[key]; cache.move_to_end(key)
            nxt[i], prev[i] = nn, pp
            counters['distance_cache_hits'] += 1
        else: pending.append(int(i))
    pending = np.asarray(pending, dtype=np.int64)
    if len(pending):
        for source in np.unique(s[pending]):
            ix = pending[s[pending] == source]
            values = online(strategy, int(source), np.unique(t[ix]))
            for i in ix:
                value, nn, pp = values[int(t[i])]
                external = (value, int(strategy.graph.node_ids[nn]) if nn >= 0 else -1,
                            int(strategy.graph.node_ids[pp]) if pp >= 0 else -1)
                distances[i], nxt[i], prev[i] = external
                key = (int(s[i]), int(t[i])); cache[key] = external; cache.move_to_end(key)
                if len(cache) > 8192: cache.popitem(last=False)
    kinds[missing & np.isfinite(distances)] = 'EXACT'
    return BatchRoutes(distances, kinds, status, nxt, prev)


def get_path(strategy, source, target):
    """CPC-only entry: exact CSR slots, or None. M3 never invokes Dijkstra."""
    counters = state(strategy); counters['path_queries'] += 1
    s, t = strategy._rows[source], strategy._rows[target]
    if s == t: return ()
    if strategy.name != 'M4':
        if lookup_ub(strategy.ubodt,s,t).status == UBStatus.OUT_OF_SCOPE: return None
        route = reconstruct_route(strategy.ubodt, s, t)
        if route is not None: return route
        if strategy.name in {'M2', 'M3'}: return None
    return online(strategy, s, [t], path=True)
