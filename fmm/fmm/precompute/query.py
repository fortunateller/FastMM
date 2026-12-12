"""Exact/absent UBODT states, grouped batches, and verified iterative routes."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import math
from numbers import Integral

import numpy as np

from ..errors import IntegrityError
from ..network.graph_builder import Graph
from .dijkstra import dijkstra_sssp
from .ubodt import UBRecord, UBStore, DISTANCE_TOL_M, SUFFIX_TOL_M


class UBStatus(IntEnum):
    HIT = 1
    SELF = 2
    MISS = 3
    OUT_OF_SCOPE = 4


@dataclass(frozen=True, slots=True)
class UBLookup:
    status: UBStatus
    record: UBRecord | None
    distance_m: float | None


@dataclass(slots=True)
class UBBatchLookup:
    status: np.ndarray
    distance_m: np.ndarray


def _node(graph, value):
    if not isinstance(value, Integral) or isinstance(value,(bool,np.bool_)):
        raise ValueError('node must be an exact integer CSR row')
    if not 0 <= value < graph.n_nodes: raise KeyError(value)
    return int(value)


def _in_scope(store, source, target):
    if store.manifest.scope == 'full': return True
    if store.od_coverage is not None: return (source,target) in store.od_coverage
    return source in store.coverage


def lookup_ub(ubodt: UBStore, n_o: int, n_d: int) -> UBLookup:
    """O(log r_s) target lookup after uint64 source pointer; mmap can incur page faults.

    Legal self is SELF/0; MISS does not prove unreachable or beyond delta.
    Uncovered sample keys are OUT_OF_SCOPE. File/version/resource errors propagate.
    """
    ubodt.check_open()
    s,t = _node(ubodt.graph,n_o),_node(ubodt.graph,n_d)
    if s == t: return UBLookup(UBStatus.SELF,None,0.)
    if not _in_scope(ubodt,s,t): return UBLookup(UBStatus.OUT_OF_SCOPE,None,None)
    block = ubodt.source_block(s)
    i = int(np.searchsorted(block['target'],t))
    if i == len(block['target']) or int(block['target'][i]) != t:
        return UBLookup(UBStatus.MISS,None,None)
    record = UBRecord(s,t,int(block['next_n'][i]),int(block['prev_n'][i]),
                      int(block['next_e'][i]),float(block['distance'][i]))
    return UBLookup(UBStatus.HIT,record,record.distance_m)


def get_ub(ubodt: UBStore, n_o: int, n_d: int) -> float | None:
    """O(log r_s); HIT exact metres, legal self=0, MISS/OUT_OF_SCOPE=None."""
    return lookup_ub(ubodt,n_o,n_d).distance_m


def _nodes(graph, a):
    a = np.asarray(a)
    if a.ndim != 1 or a.dtype.kind not in 'iu': raise ValueError('nodes must be a 1D integer array')
    if np.any(a >= graph.n_nodes) or np.any(a < 0): raise KeyError('node outside graph')
    return a.astype(np.int64,copy=False)


def lookup_ub_batch(ubodt: UBStore, n_o: np.ndarray, n_d: np.ndarray) -> UBBatchLookup:
    """Bounded 16384-key chunks, vectorized binary search in source-local intervals.

    Status uint8: 1 HIT, 2 SELF, 3 MISS, 4 OUT_OF_SCOPE. Missing distance is NaN.
    Source_ptr supplies each query's group boundaries; all groups advance their
    binary searches together, avoiding a Python loop even when each source is
    different. This is source-group searchsorted semantics with vector bounds.
    Result arrays O(N); temporaries O(min(N,16384)). No N*V broadcast. Batch
    reads mapped columns directly; the optional scalar source-copy LRU is not
    populated, but its declared per-source budget is still enforced. Requests
    over 65536 on tables larger than 256 MiB periodically release mapped working-set pages (on Windows this
    trims this process's working set, not the OS file cache); benchmark includes
    that cost. Ordinary small matching batches do not invoke this policy.
    """
    ubodt.check_open()
    sources,targets = _nodes(ubodt.graph,n_o),_nodes(ubodt.graph,n_d)
    if sources.shape != targets.shape: raise ValueError('source/target shapes differ')
    statuses = np.full(len(sources),UBStatus.MISS,dtype=np.uint8)
    distances = np.full(len(sources),np.nan,dtype=np.float64)
    trim_large = len(sources)>65536 and ubodt.manifest.record_count*24>256*1024**2
    for begin in range(0,len(sources),16384):
        end = min(begin+16384,len(sources))
        s,t = sources[begin:end],targets[begin:end]
        output = np.arange(begin,end,dtype=np.int64)
        self_mask = s == t
        statuses[output[self_mask]] = UBStatus.SELF
        distances[output[self_mask]] = 0.
        covered = ~self_mask
        if ubodt.manifest.scope == 'sample':
            if ubodt.od_coverage is not None:
                n=np.uint64(ubodt.graph.n_nodes)
                allowed=np.array(sorted(np.uint64(u)*n+np.uint64(v) for u,v in ubodt.od_coverage),dtype=np.uint64)
                covered &= np.isin(s.astype(np.uint64)*n+t.astype(np.uint64),allowed)
            else:
                covered &= np.isin(s,np.asarray(sorted(ubodt.coverage),dtype=np.int64))
            statuses[output[~covered & ~self_mask]] = UBStatus.OUT_OF_SCOPE
        if not covered.any(): continue
        output,s,t = output[covered],s[covered],t[covered]
        ptr=ubodt.columns['source_ptr']
        lower=np.array(ptr[s],dtype=np.int64)
        upper=np.array(ptr[s+1],dtype=np.int64)
        ends=upper.copy()
        if ubodt.cache_bytes and np.any((upper-lower)*24>ubodt.cache_bytes):
            from .ubodt import ResourceBudgetError
            raise ResourceBudgetError('source exceeds configured cache budget')
        target_column=ubodt.columns['target']
        while True:
            active=np.flatnonzero(lower<upper)
            if not len(active):break
            middle=(lower[active]+upper[active])//2
            smaller=target_column[middle]<t[active]
            lower[active[smaller]]=middle[smaller]+1
            upper[active[~smaller]]=middle[~smaller]
        active=np.flatnonzero(lower<ends)
        equal=target_column[lower[active]]==t[active]
        positions=active[equal]
        statuses[output[positions]]=UBStatus.HIT
        distances[output[positions]]=ubodt.columns['distance'][lower[positions]]
        if trim_large:
            from .official import trim_mapped_pages
            trim_mapped_pages(ubodt.columns)
    return UBBatchLookup(statuses,distances)


def shortest_route(graph: Graph, n_o: int, n_d: int) -> tuple[float, tuple[int,...]] | None:
    """Reuse W8-T1 exact unbounded routing; return CSR slots, no UBODT dependency."""
    s,t = _node(graph,n_o),_node(graph,n_d)
    if s == t: return 0.,()
    result = dijkstra_sssp(graph,s)
    if not np.isfinite(result.dist[t]): return None
    route,seen,current = [],set(),t
    while current != s:
        if current in seen or len(route) >= graph.n_nodes: raise IntegrityError('online predecessor cycle')
        seen.add(current)
        parent,edge = int(result.pred_node[current]),int(result.pred_edge[current])
        if parent < 0 or not graph.index[parent] <= edge < graph.index[parent+1] or graph.targets[edge] != current:
            raise IntegrityError('online predecessor edge mismatch')
        route.append(edge); current=parent
    route.reverse()
    if abs(math.fsum(float(graph.weights[e]) for e in route)-result.dist[t]) > DISTANCE_TOL_M:
        raise IntegrityError('online path length mismatch')
    return float(result.dist[t]),tuple(route)


def reconstruct_route(ubodt: UBStore, n_o: int, n_d: int,
                      *, max_steps: int | None = None) -> tuple[int,...] | None:
    """Formula(5) as iteration: complete CSR-slot path or None on FIRST miss only.

    Each later suffix must HIT, strictly descend and decompose within 1e-7m;
    actual directed edge checked at every step. Cycles, missing suffix, >V steps
    or caller's resource cap raise IntegrityError, never return partial success.
    """
    root = lookup_ub(ubodt,n_o,n_d)
    if root.status == UBStatus.SELF: return ()
    if root.status != UBStatus.HIT: return None
    g = ubodt.graph
    cap = g.n_nodes
    if max_steps is not None:
        if not isinstance(max_steps,Integral) or isinstance(max_steps,(bool,np.bool_)) or max_steps < 1:
            raise ValueError('max_steps must be positive')
        cap = min(cap,int(max_steps))
    current,target,route,seen = int(n_o),int(n_d),[],set()
    item = root
    while current != target:
        if current in seen or len(route) >= cap: raise IntegrityError('route cycle or step resource cap exceeded')
        seen.add(current)
        if item.status != UBStatus.HIT: raise IntegrityError('HIT route missing required suffix')
        record = item.record
        edge,nxt = record.next_e,record.next_n
        if not g.index[current] <= edge < g.index[current+1] or int(g.targets[edge]) != nxt:
            raise IntegrityError('route edge direction/identity mismatch')
        suffix = lookup_ub(ubodt,nxt,target)
        if suffix.status not in (UBStatus.HIT,UBStatus.SELF): raise IntegrityError('route missing required suffix')
        if suffix.distance_m >= item.distance_m or abs(item.distance_m-(float(g.weights[edge])+suffix.distance_m)) > SUFFIX_TOL_M:
            raise IntegrityError('suffix distance decrease/decomposition mismatch')
        route.append(edge); current=nxt; item=suffix
    if abs(math.fsum(float(g.weights[e]) for e in route)-root.distance_m) > DISTANCE_TOL_M:
        raise IntegrityError('complete route weight differs from exact distance')
    return tuple(route)


@dataclass(frozen=True,slots=True)
class RouteDistance:
    value_m: float | None
    kind: str
    route_key: tuple[int,int] | None
    edge_indices: tuple[int,...] | None = None

    @property
    def status(self):return self.kind

    @property
    def distance_m(self):return self.value_m


def resolve_route(graph: Graph, ubodt: UBStore | None, n_o: int, n_d: int, *,
                   mode: str, delta_m: float | None = None) -> RouteDistance:
    """Small routing policy adapter, not an HMM. M2/M3 only mark ESTIMATE.

    M4 never queries the store; M1 ordinary MISS runs exact W8-T1. OOS is
    explicit and errors propagate. Estimated distance never fabricates a path.
    """
    if mode not in {'M1','M2','M3','M4'}: raise ValueError('unknown routing mode')
    if mode == 'M4':
        exact = shortest_route(graph,n_o,n_d)
        return RouteDistance(None,'UNREACHABLE',None) if exact is None else RouteDistance(exact[0],'EXACT',(int(n_o),int(n_d)),exact[1])
    if ubodt is None: raise ValueError('M1/M2/M3 require UBStore')
    if ubodt.graph.version != graph.version: raise IntegrityError('routing graph/store differ')
    value = lookup_ub(ubodt,n_o,n_d)
    if value.status == UBStatus.OUT_OF_SCOPE: return RouteDistance(None,'OUT_OF_SCOPE',None)
    if value.status in (UBStatus.HIT,UBStatus.SELF):
        return RouteDistance(value.distance_m,'EXACT',(int(n_o),int(n_d)))
    if mode == 'M1':
        exact = shortest_route(graph,n_o,n_d)
        return RouteDistance(None,'UNREACHABLE',None) if exact is None else RouteDistance(exact[0],'EXACT',(int(n_o),int(n_d)),exact[1])
    # Paper section 7 M2/M3: delta is an explicit mode-level estimate,
    # not an exact shortest distance and never a complete road path.
    if delta_m is not None and delta_m != ubodt.manifest.delta_m:
        raise ValueError('estimate delta must match table delta')
    return RouteDistance(ubodt.manifest.delta_m,'ESTIMATE',None)
