"""CS -> projection -> OPI -> deferred CPC -> directed continuous geometry."""
from dataclasses import dataclass, replace
import time
import numpy as np
from shapely.geometry import LineString
from shapely.ops import substring
from ..errors import IntegrityError
from ..spatial.search import search_candidates_batch
from ..precompute.long_route import detect_gaps
from .viterbi import viterbi_decode
from .routing import state
from .transition import _unit


@dataclass
class MatchResult:
    traj_id: int
    matched: bool
    opath: list
    cpath: list[int]
    geometry: LineString | None
    score: float
    reason: str
    diag: dict


def _needs_route(a,b,strategy,network):
    if a.eid != b.eid: return True
    if a.offset <= b.offset: return False
    return not (strategy.model_profile == 'official_compat' and
                a.offset-b.offset < network.edges[a.eid].length*strategy.reverse_tolerance)


def build_cpath(opath, strategy, network):
    """Recover only selected routes; CSR slot -> external eid, preserve repeats.

    Same-edge forward/tolerated jitter stays on the current edge. A real
    backward move must travel a directed cycle, including a repeated edge.
    Missing suffix, wrong direction and incomplete recovery are never success.
    """
    if not opath: return []
    path = [opath[0].eid]
    for a,b in zip(opath,opath[1:]):
        if not _needs_route(a,b,strategy,network): continue
        left,right = network.edges[a.eid],network.edges[b.eid]
        route = strategy.get_path(left.target,right.source)
        if route is None: raise IntegrityError('selected route unavailable')
        path.extend(int(strategy.graph.edge_ids[e]) for e in route)
        path.append(b.eid)
    for left,right in zip(path,path[1:]):
        if network.edges[left].target != network.edges[right].source:
            raise IntegrityError('cpath directed topology discontinuity')
    return path


def build_geometry(cpath, opath, network, *, tolerance=1e-5):
    """Orient geometries to source->target, join, and clip to first/last feet.

    Tolerated same-edge jitter uses the final projected offset as endpoint;
    intervening observations need not be monotone under that official model.
    No straight GPS connectors are inserted across missing road geometry.
    """
    if not cpath: return None
    lines = []
    for eid in cpath:
        e = network.edges[eid]; coords = np.asarray(e.geometry.coords,dtype=float)
        source,target = network.nodes[e.source],network.nodes[e.target]
        start,end = np.array([source.x,source.y]),np.array([target.x,target.y])
        direct = np.linalg.norm(coords[0]-start)+np.linalg.norm(coords[-1]-end)
        reverse = np.linalg.norm(coords[-1]-start)+np.linalg.norm(coords[0]-end)
        if reverse < direct: coords = coords[::-1]
        if np.linalg.norm(coords[0]-start)>tolerance or np.linalg.norm(coords[-1]-end)>tolerance:
            raise IntegrityError('edge geometry endpoints differ from nodes')
        lines.append(LineString(coords))
    for a,b in zip(lines,lines[1:]):
        if np.linalg.norm(np.array(a.coords[-1])-np.array(b.coords[0]))>tolerance:
            raise IntegrityError('cpath geometry discontinuity')
    if len(lines) == 1:
        result = substring(lines[0],opath[0].offset,opath[-1].offset)
        return LineString([result.coords[0],result.coords[0]]) if result.geom_type == 'Point' else result
    parts = [substring(lines[0],opath[0].offset,lines[0].length),*lines[1:-1],
             substring(lines[-1],0,opath[-1].offset)]
    coords = []
    for part in parts:
        values = list(part.coords)
        if coords and np.linalg.norm(np.array(coords[-1])-np.array(values[0]))>tolerance:
            raise IntegrityError('clipped geometry discontinuity')
        coords.extend(values if not coords else values[1:])
    if len(coords)==1: coords.append(coords[0])
    return LineString(coords)


def match_trajectory(gps_points, traj_id, *, network, index, strategy, sigma,
                     k=8, radius=300., reverse_tolerance=0., score_mode='log_sum',
                     build_geometry=True):
    """Four modes share scoring; M2 re-decodes ENTIRE segment with exact M1.

    Empty layers may be skipped by the decoder for diagnosis, but an incomplete
    observation path is not reported as a successfully matched trajectory.
    """
    start = time.perf_counter()
    _unit(reverse_tolerance)
    if strategy.network is not network: raise ValueError('strategy network must be matching network')
    if strategy.reverse_tolerance != reverse_tolerance:
        strategy = replace(strategy,reverse_tolerance=reverse_tolerance)
    before = dict(state(strategy))
    points = np.asarray(gps_points,dtype=float)
    if points.ndim != 2 or points.shape[1:] != (2,) or not np.isfinite(points).all():
        raise ValueError('GPS must be finite (N,2)')
    cs = {}; t = time.perf_counter()
    layers = search_candidates_batch(index,network,points[:,0],points[:,1],radius=radius,k=k,timings=cs)
    candidate_s = time.perf_counter()-t
    diag = dict(candidate_s=candidate_s,projection_s=cs.get('project_s',0.),candidate_details=cs,
                cpc_s=0.,geometry_s=0.,m2_redecoded=False,n_points=len(points),
                candidate_counts=list(map(len,layers)))
    t = time.perf_counter()
    decoded = viterbi_decode(layers,points,strategy,sigma=sigma,reverse_tolerance=reverse_tolerance,score_mode=score_mode)
    diag['viterbi_s'] = time.perf_counter()-t
    diag['decode'] = decoded.diag
    extra_counters = {}
    def result(ok, reason, cpath=None, geometry=None):
        now = state(strategy)
        diag.update({key:now[key]-before.get(key,0)+extra_counters.get(key,0)
                     for key in set(now)|set(before)|set(extra_counters)})
        for key in ('ubodt_hits','ubodt_queries','dijkstra_calls','path_queries'): diag.setdefault(key,0)
        diag['ubodt_hit_rate']=diag['ubodt_hits']/diag['ubodt_queries'] if diag['ubodt_queries'] else None
        diag['transition_count']=decoded.diag['transition_count']+diag.get('initial_transition_count',0)
        diag['reverse_count']=decoded.diag['reverse_count']+diag.get('initial_decode',{}).get('reverse_count',0)
        diag['total_s']=time.perf_counter()-start
        diag['unmatched_points']=decoded.n_unmatched
        return MatchResult(int(traj_id),ok,decoded.best_candidates,cpath or [],geometry,decoded.score,reason,diag)
    if decoded.diag['reason']: return result(False,decoded.diag['reason'])
    if decoded.n_unmatched: return result(False,'empty_candidates')
    if strategy.name in {'M2','M3'}:
        gaps = detect_gaps(decoded.best_candidates,strategy,delta=strategy.delta)
        diag['selected_gaps']=len(gaps)
        if gaps and strategy.name=='M3': return result(False,'gap_exceeds_delta')
        if gaps:
            exact = replace(strategy,name='M1')
            diag['initial_decode'] = decoded.diag
            diag['initial_transition_count']=decoded.diag['transition_count']
            t = time.perf_counter()
            decoded = viterbi_decode(layers,points,exact,sigma=sigma,reverse_tolerance=reverse_tolerance,score_mode=score_mode)
            diag['viterbi_s'] += time.perf_counter()-t
            diag['decode']=decoded.diag;diag['m2_redecoded']=True
            extra_counters = dict(state(exact))
            # CPC must use exact M1 as well. Retain initial strategy counters.
            original = strategy
            initial = {key:state(original)[key]-before.get(key,0) for key in state(original)}
            strategy = exact; before = {}
            extra_counters = initial
            if decoded.diag['reason']: return result(False,decoded.diag['reason'])
    t = time.perf_counter()
    try:
        cpath = build_cpath(decoded.best_candidates,strategy,network)
        diag['cpc_s']=time.perf_counter()-t
        geometry = None
        if build_geometry:
            t = time.perf_counter()
            geometry = globals()['build_geometry'](cpath,decoded.best_candidates,network)
            diag['geometry_s']=time.perf_counter()-t
    except IntegrityError as error:
        diag['recovery_error']=str(error)
        return result(False,'path_recovery_failed')
    return result(True,'',cpath,geometry)


def match_trajectories(trajectories, **kwargs):
    return [match_trajectory(points,tid,**kwargs) for tid,points in trajectories]
