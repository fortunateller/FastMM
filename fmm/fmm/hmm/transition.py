"""FMM eqs.9/10/15 (PDF pp10/11/14), routing policy independent of scoring.

paper_ratio and official_compat are explicit profiles. Paper penalty factor is
NOT the official --reverse_tolerance. Eq.15's second branch uses b.target,
confirmed visually on PDF p14/printed p559 and Figure 8(b); first branch wins.
Node IDs in Edge are original IDs; UBRecord nodes are CSR ROWS. Convert at the
strategy boundary, never compare a CSR row directly with an original node ID.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import math
from numbers import Integral
import numpy as np

from ..errors import GraphVersionError
from ..network.graph_builder import build_graph, CSRGraph
from ..network.schema import Edge, NetworkData
from ..precompute.query import (RouteDistance, UBStatus, lookup_ub, resolve_route)
from ..precompute.ubodt import UBRecord, UBStore


def _positive(value, name, *, zero=True):
    v = float(value)
    if not math.isfinite(v) or (v < 0 if zero else v <= 0):
        raise ValueError(f'{name} must be finite and nonnegative' if zero else f'{name} must be finite and positive')
    return v


def _unit(value):
    v = _positive(value, 'factor')
    if v > 1: raise ValueError('factor must be in [0,1]')
    return v


@dataclass
class RouteQueryStrategy:
    """Original-node-ID adapter for W8 resolve_route; preserves all four kinds.

    M1: exact table hit, Dijkstra on MISS; M2/M3: delta ESTIMATE on MISS;
    M4: Dijkstra. Trajectory-level M2 re-decode/M3 rejection belongs to decoder.
    OUT_OF_SCOPE never becomes estimate. Network/table/CSR versions must match.
    """
    name: str
    ubodt: UBStore | None = None
    network: NetworkData | None = None
    delta: float = 1000.
    graph: CSRGraph | None = None
    model_profile: str = 'paper_ratio'
    reverse_tolerance: float = 0.
    paper_penalty_factor: float = 0.
    _rows: dict = field(init=False, repr=False)

    def __post_init__(self):
        if self.name not in {'M1','M2','M3','M4'}: raise ValueError('unknown routing mode')
        if self.model_profile not in {'paper_ratio','official_compat'}: raise ValueError('unknown model profile')
        self.delta = _positive(self.delta,'delta',zero=False)
        self.reverse_tolerance = _unit(self.reverse_tolerance)
        self.paper_penalty_factor = _unit(self.paper_penalty_factor)
        if self.model_profile == 'paper_ratio' and self.reverse_tolerance:
            raise ValueError('paper profile uses paper_penalty_factor, not reverse_tolerance')
        if self.model_profile == 'official_compat' and self.paper_penalty_factor:
            raise ValueError('official profile has no paper penalty')
        if self.graph is None:
            if self.ubodt is not None: self.graph = self.ubodt.graph
            elif self.network is not None: self.graph = build_graph(self.network,backend='csr')
            else: raise ValueError('graph or network required')
        if self.network is not None:
            if self.network.manifest is None or self.network.manifest.graph_version != self.graph.graph_version:
                raise GraphVersionError('network and routing graph differ')
        if self.name != 'M4' and self.ubodt is None: raise ValueError('mode requires UBStore')
        if self.ubodt is not None:
            if self.ubodt.graph.version != self.graph.version: raise GraphVersionError('table graph differs')
            if self.delta != self.ubodt.manifest.delta_m: raise ValueError('delta differs from table')
        self._rows = {int(n):i for i,n in enumerate(self.graph.node_ids)}

    def query(self, n_o: int, n_d: int) -> RouteDistance:
        if any(not isinstance(n,Integral) or isinstance(n,(bool,np.bool_)) for n in (n_o,n_d)):
            raise ValueError('routing requires exact integer external node IDs')
        return resolve_route(self.graph,self.ubodt,self._rows[n_o],self._rows[n_d],
                             mode=self.name,delta_m=self.delta)

    def query_batch(self, sources, targets):
        """W11 batch distance-only entry; path recovery is deferred to CPC."""
        from .routing import query_batch
        return query_batch(self, sources, targets)

    def get_path(self, source, target):
        from .routing import get_path
        return get_path(self, source, target)

    def clear_cache(self):
        from .routing import state
        state(self)
        self._distance_cache.clear()

    def reset_diagnostics(self):
        from .routing import state
        state(self).clear()

    def details(self, n_o: int, n_d: int, route: RouteDistance):
        """Return (actual_table_hit, record_with_original_node_IDs), bounded cache."""
        hit, record = False, None
        if self.name != 'M4':
            value = lookup_ub(self.ubodt,self._rows[n_o],self._rows[n_d])
            hit = value.status == UBStatus.HIT
            record = value.record
        if record is None and route.kind == 'EXACT' and route.edge_indices:
            edges = route.edge_indices
            record = UBRecord(self._rows[n_o],self._rows[n_d],int(self.graph.targets[edges[0]]),
                              int(np.searchsorted(self.graph.index,edges[-1],side='right')-1),
                              int(edges[0]),route.value_m)
        if record is not None:
            ids = self.graph.node_ids
            record = UBRecord(int(ids[record.source]),int(ids[record.target]),int(ids[record.next_n]),
                              int(ids[record.prev_n]),record.next_e,record.distance_m)
        return hit, record


def reverse_penalty(lambda_c: float, record: UBRecord | None, edge_a: Edge, edge_b: Edge, *, pf: float = 0.) -> tuple[float,bool]:
    """Paper eq.15 only; pf is a paper factor, NOT --reverse_tolerance.

    record.next_n == a.source: +pf*a.length; ELSE IF prev_n == b.target:
    +pf*b.length. Record endpoints MUST be original node IDs (strategy converts).
    Detection remains true with pf=0. Missing/estimated route has no record.
    Increasing lambda need not lower min/max if lambda<d; no monotonic claim.
    """
    value = float(lambda_c)
    if math.isnan(value) or value < 0: raise ValueError('invalid route distance')
    p = _unit(pf)
    if record is None: return value,False
    if record.next_n == edge_a.source: return value+p*edge_a.length,True
    if record.prev_n == edge_b.target: return value+p*edge_b.length,True
    return value,False


def candidate_distance(edge_a: Edge, offset_a: float, edge_b: Edge, offset_b: float,
                       strategy: RouteQueryStrategy) -> tuple[float,dict]:
    """Eq.9: same edge forward => offset difference; reverse/different =>
    a.length-offset_a + route(a.target,b.source) + offset_b.
    Same-node zero is exact. Unreachable/OOS => inf with explicit kind.
    Official same-edge backward tolerance is STRICT '< L*tolerance', not <=.
    """
    a,b = _positive(offset_a,'offset_a'),_positive(offset_b,'offset_b')
    for e,v in ((edge_a,a),(edge_b,b)):
        _positive(e.length,'edge length',zero=False)
        if v > e.length: raise ValueError('offset outside edge')
        if strategy.network is not None and strategy.network.edges.get(e.eid) != e:
            raise GraphVersionError('edge does not belong to strategy network')
    same = edge_a.eid == edge_b.eid
    case = 'same_edge_forward' if same and a <= b else ('same_edge_reverse' if same else 'different_edge')
    info = dict(case=case,ubodt_hit=False,raw=None,penalized=None,kind='EXACT',
                route_key=None,reverse_detected=False,tolerance_applied=False)
    record = None
    if case == 'same_edge_forward':
        raw = b-a
    elif same and strategy.model_profile == 'official_compat' and a-b < edge_a.length*strategy.reverse_tolerance:
        raw = 0.
        info.update(reverse_detected=True,tolerance_applied=True)
    else:
        route = strategy.query(edge_a.target,edge_b.source)
        info.update(kind=route.kind,route_key=route.route_key)
        if route.value_m is None:
            raw = math.inf
        else:
            raw = edge_a.length-a+route.value_m+b
            hit,record = strategy.details(edge_a.target,edge_b.source,route)
            info['ubodt_hit'] = hit
    info['raw'] = raw
    penalized,reverse = reverse_penalty(raw,record,edge_a,edge_b,pf=strategy.paper_penalty_factor)
    # Diagnostic U-turn flag also covers a direct a->opposite(a) at a shared
    # endpoint; there is no intermediate UB record, so eq.15 adds no penalty.
    direction_flip = edge_a.source == edge_b.target and edge_a.target == edge_b.source
    info['reverse_detected'] |= reverse or case == 'same_edge_reverse' or direction_flip
    info['penalized'] = penalized
    return penalized,info


def transition_probability_batch(dist_euclid: np.ndarray, lambda_c: np.ndarray,
                                 *, model_profile: str = 'paper_ratio') -> np.ndarray:
    """Vectorized broadcast eq.10. 0/0=1 by explicit engineering convention.

    Finite d>=0; lambda>=0 allows +inf for absent route => zero score. Reject
    NaN/negative. No positive floor modifies small distances. Official uses
    1 if d>=lambda else d/lambda, different from paper when 0<=lambda<d.
    """
    d,l = np.broadcast_arrays(np.asarray(dist_euclid,dtype=float),np.asarray(lambda_c,dtype=float))
    if np.any(~np.isfinite(d)) or np.any(d<0) or np.any(np.isnan(l)) or np.any(l<0):
        raise ValueError('invalid observation or route distances')
    if model_profile not in {'paper_ratio','official_compat'}: raise ValueError('unknown model profile')
    den = np.maximum(d,l)
    out = np.ones(d.shape,dtype=np.float64)
    num = np.minimum(d,l) if model_profile == 'paper_ratio' else d
    with np.errstate(under='ignore'):
        np.divide(num,den,out=out,where=den>0)
    return out


def transition_probability(dist_euclid: float, lambda_c: float, *, min_floor: float = 1e-9,
                           model_profile: str = 'paper_ratio') -> float:
    """Scalar eq.10; min_floor validated for compatibility, not added to distances.

    Using max(distance,min_floor) would change legitimate tiny-distance ratios;
    masked zero division is exact and needs no floor.
    """
    _positive(min_floor,'min_floor',zero=False)
    return float(transition_probability_batch(dist_euclid,lambda_c,model_profile=model_profile))
