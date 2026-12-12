"""Streaming Viterbi with exact impossible masks and three explicit objectives."""
from dataclasses import dataclass, replace
import time
import numpy as np
from .emission import log_emission_probability
from .transition import transition_probability_batch, _unit
from .routing import state
from ..errors import GraphVersionError


@dataclass
class ViterbiResult:
    best_indices: np.ndarray
    best_candidates: list
    score: float
    n_unmatched: int
    log_likelihoods: np.ndarray
    diag: dict


def candidate_distance_matrix(left, right, strategy):
    """Broadcast offsets/edge fields; one batch query for all needed OD keys."""
    network = strategy.network
    if network is None: raise ValueError('candidate decoding requires network')
    def fields(layer):
        edges = [network.edges[c.eid] for c in layer]
        for c, e in zip(layer, edges):
            if not np.isfinite(c.offset) or not 0 <= c.offset <= e.length+1e-7:
                raise ValueError('candidate offset outside edge')
            if c.graph_version and c.graph_version != network.manifest.graph_version:
                raise GraphVersionError('candidate graph differs')
        return [np.asarray(v) for v in ([e.eid for e in edges], [e.source for e in edges],
                [e.target for e in edges], [e.length for e in edges],
                [min(c.offset,e.length) for c,e in zip(layer,edges)])]
    a = [v[:,None] for v in fields(left)]
    b = [v[None,:] for v in fields(right)]
    shape = (len(left), len(right))
    same = a[0] == b[0]
    forward = same & (a[4] <= b[4])
    tolerated = same & ~forward & (a[4]-b[4] < a[3]*strategy.reverse_tolerance) if strategy.model_profile == 'official_compat' else np.zeros(shape,bool)
    need = ~(forward | tolerated)
    kinds = np.full(shape, 'EXACT', dtype='<U16')
    distance = np.where(forward, b[4]-a[4], 0.)
    reverse = (same & ~forward) | ((a[1] == b[2]) & (a[2] == b[1]))
    if need.any():
        origins = np.broadcast_to(a[2],shape)[need]
        destinations = np.broadcast_to(b[1],shape)[need]
        route = strategy.query_batch(origins, destinations)
        distance[need] = np.broadcast_to(a[3]-a[4]+b[4],shape)[need] + route.distance
        kinds[need] = route.kind
        if strategy.model_profile == 'paper_ratio':
            has_record = (route.kind == 'EXACT') & (origins != destinations)
            first = has_record & (route.next_node == np.broadcast_to(a[1],shape)[need])
            last = has_record & ~first & (route.prev_node == np.broadcast_to(b[2],shape)[need])
            distance[need] += strategy.paper_penalty_factor * (
                first*np.broadcast_to(a[3],shape)[need] + last*np.broadcast_to(b[3],shape)[need])
            reverse[need] |= first | last
    return distance, dict(kind=kinds, reverse=reverse, tolerance=tolerated)


def viterbi_decode(traj_candidates, gps_points, strategy, *, sigma,
                   reverse_tolerance=0., score_mode='log_sum',
                   penalty_mode='additive', allow_empty=True):
    """Default log_sum is stable standard HMM, distinct from paper eq.12.

    sum_prod starts at zero, adds tp*ep of the NEXT point (literal eq.12).
    prod includes first ep and multiplies. Underflow can destroy its optimum.
    Zero tp remains impossible (-inf), never floored into a feasible link.
    masked logarithms avoid NaN. additive/replace use the same penalized tp:
    log(tp_pen)-log(tp_raw) is algebraically equivalent only on positive links;
    using log(lambda_pen/lambda_raw) blindly would be wrong across min/max.
    log_likelihoods stores selected-prefix scores in the chosen score domain;
    unmatched positions contain NaN, best_indices=-1; failed decoding has no
    selected candidates, score=-inf, with an explicit diagnostic reason.
    """
    started = time.perf_counter()
    _unit(reverse_tolerance)
    if reverse_tolerance != strategy.reverse_tolerance:
        strategy = replace(strategy, reverse_tolerance=reverse_tolerance)
    if score_mode not in {'log_sum','sum_prod','prod'}: raise ValueError('unknown score mode')
    if penalty_mode not in {'additive','replace'}: raise ValueError('unknown penalty mode')
    points = np.asarray(gps_points,dtype=float)
    n = len(traj_candidates)
    if points.shape != (n,2) or not np.isfinite(points).all(): raise ValueError('finite (N,2) GPS required')
    log_emission_probability(np.array([]),sigma)
    active = [i for i,c in enumerate(traj_candidates) if c]
    if len(active) != n and not allow_empty: raise ValueError('empty candidate layer')
    indices = np.full(n,-1,dtype=np.int64); prefixes = np.full(n,np.nan)
    before = dict(state(strategy))
    diag = dict(score_mode=score_mode, penalty_mode=penalty_mode, reason='',
                transition_count=0, reverse_count=0, emission_s=0., transition_s=0.,
                recurrence_s=0., backtrace_s=0., zero_probability_policy='impossible_mask_no_floor')
    def finish(candidates, score):
        counters = state(strategy)
        diag.update({k: counters[k]-before.get(k,0) for k in set(counters)|set(before)})
        for key in ('ubodt_hits','ubodt_queries','dijkstra_calls','path_queries'): diag.setdefault(key,0)
        diag['ubodt_hit_rate'] = diag['ubodt_hits']/diag['ubodt_queries'] if diag['ubodt_queries'] else None
        diag['total_s'] = time.perf_counter()-started
        return ViterbiResult(indices,candidates,float(score),n-len(active),prefixes,diag)
    if not active:
        diag['reason'] = 'no_candidates'
        return finish([], -np.inf)
    first = active[0]
    t = time.perf_counter()
    logs = log_emission_probability([c.dist for c in traj_candidates[first]],sigma)
    with np.errstate(under='ignore',over='ignore'):
        score = logs.copy() if score_mode == 'log_sum' else (np.exp(logs) if score_mode == 'prod' else np.zeros(len(logs)))
    diag['emission_s'] += time.perf_counter()-t
    pointers, scores = [None], [score.copy()]
    for previous, current in zip(active,active[1:]):
        t = time.perf_counter()
        logs = log_emission_probability([c.dist for c in traj_candidates[current]],sigma)
        diag['emission_s'] += time.perf_counter()-t
        t = time.perf_counter()
        distances, info = candidate_distance_matrix(traj_candidates[previous],traj_candidates[current],strategy)
        tp = transition_probability_batch(float(np.linalg.norm(points[current]-points[previous])), distances,
                                          model_profile=strategy.model_profile)
        diag['transition_count'] += tp.size
        diag['reverse_count'] += int(info['reverse'].sum())
        diag['transition_s'] += time.perf_counter()-t
        t = time.perf_counter()
        possible = (tp > 0) & (info['kind'] != 'OUT_OF_SCOPE')
        with np.errstate(under='ignore',over='ignore'):
            if score_mode == 'log_sum':
                logtp = np.full(tp.shape,-np.inf)
                np.log(tp,out=logtp,where=possible)
                proposals = score[:,None]+logtp+logs[None,:]
            elif score_mode == 'sum_prod': proposals = score[:,None]+tp*np.exp(logs)[None,:]
            else: proposals = score[:,None]*tp*np.exp(logs)[None,:]
        proposals[~possible | ~np.isfinite(score)[:,None]] = -np.inf
        parent = np.argmax(proposals,axis=0)
        score = proposals[parent,np.arange(proposals.shape[1])]
        pointers.append(parent); scores.append(score.copy())
        diag['recurrence_s'] += time.perf_counter()-t
        if not np.isfinite(score).any():
            diag['reason'] = 'all_transitions_impossible'
            return finish([], -np.inf)
    t = time.perf_counter()
    j = int(np.argmax(score)); final_score = float(score[j])
    selected = []
    for position in range(len(active)-1,-1,-1):
        i = active[position]; indices[i] = j; prefixes[i] = scores[position][j]
        selected.append(traj_candidates[i][j])
        if position: j = int(pointers[position][j])
    selected.reverse()
    diag['backtrace_s'] = time.perf_counter()-t
    return finish(selected,final_score)
