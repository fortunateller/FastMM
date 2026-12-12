"""Inspect selected candidate links, never turn a delta estimate into a path."""
from dataclasses import replace
import numpy as np


def detect_gaps(opath, strategy, *, delta):
    if delta != strategy.delta: raise ValueError('delta differs from strategy')
    if len(opath) < 2: return []
    from ..hmm.viterbi import candidate_distance_matrix
    gaps = []
    for i,(a,b) in enumerate(zip(opath,opath[1:])):
        _, info = candidate_distance_matrix([a],[b],strategy)
        if info['kind'][0,0] != 'EXACT': gaps.append((i,a,b))
    return gaps


def resolve_gaps(opath, strategy, network, *, mode):
    """M2 warms exact M1 distances; CALLER MUST re-decode all candidate layers.

    Returning the same opath is diagnostic only, never a repaired optimum.
    M3 reports gaps and performs no online search.
    """
    if mode not in {'M2','M3'}: raise ValueError('gap mode must be M2/M3')
    gaps = detect_gaps(opath,strategy,delta=strategy.delta)
    diag = dict(gap_count=len(gaps), requires_redecode=bool(gaps and mode=='M2'))
    if gaps and mode == 'M2':
        exact = replace(strategy,name='M1')
        origins = np.array([network.edges[a.eid].target for _,a,b in gaps],dtype=np.int64)
        targets = np.array([network.edges[b.eid].source for _,a,b in gaps],dtype=np.int64)
        exact.query_batch(origins,targets)
        diag['exact_strategy'] = exact
    return opath,diag
