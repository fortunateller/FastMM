"""Calibration-only candidate-chain evaluator; no CPC/GC or production pipeline.

Every input retains dataset/vehicle/source rows. Split by vehicle BEFORE fitting;
held-out observations are not used for parameter selection. Scores are explicit
paper_sum or log_product; the latter is an engineering choice for paper_ratio.
Proxy metrics never imply ground-truth accuracy. Missing layers fail the entire
trajectory, as do selected ESTIMATE transitions in M3 (no fabricated route).
"""
from __future__ import annotations
from dataclasses import dataclass, field
import math
import numpy as np
import pandas as pd

from ..spatial import search_candidates_batch
from ..spatial.index import EdgeIndex
from ..network.schema import NetworkData
from .emission import emission_probability, log_emission_probability
from .transition import RouteQueryStrategy, candidate_distance, transition_probability_batch


@dataclass
class Trajectory:
    trajectory_id: str
    xy: np.ndarray
    dataset: str
    vehicle: str
    source_rows: list = field(default_factory=list)

    def __post_init__(self):
        self.xy = np.asarray(self.xy,dtype=np.float64)
        if self.xy.ndim != 2 or self.xy.shape[1] != 2 or len(self.xy)<2 or not np.isfinite(self.xy).all():
            raise ValueError('trajectory needs at least two finite projected XY points')
        if self.source_rows and len(self.source_rows) != len(self.xy): raise ValueError('source row count differs')


@dataclass
class MatchResult:
    status: str
    candidates: list = field(default_factory=list)
    distances_m: list = field(default_factory=list)
    reverse_flags: list = field(default_factory=list)
    kinds: list = field(default_factory=list)
    score: float | None = None


@dataclass
class PreparedTrajectory:
    trajectory: Trajectory
    layers: list
    distances: list
    diagnostics: list
    mode: str


def prepare_trajectories(trajs, network, index, *, strategy=None, k=8, radius=300.):
    """Reuse exact W9 candidates and eq.9 distances across parameter scans."""
    from ..crs import metric_crs
    metric_crs(network.srid)
    if strategy is None: strategy=RouteQueryStrategy('M4',network=network)
    if strategy.model_profile != 'paper_ratio' or strategy.paper_penalty_factor:
        raise ValueError('prepare neutral raw paper distances, apply profile at evaluation')
    prepared=[]
    for traj in trajs:
        layers=search_candidates_batch(index,network,traj.xy[:,0],traj.xy[:,1],k=k,radius=radius)
        distances,diagnostics=[],[]
        for left,right in zip(layers,layers[1:]):
            matrix=np.empty((len(left),len(right)),dtype=float)
            info=np.empty(matrix.shape,dtype=object)
            for i,a in enumerate(left):
                for j,b in enumerate(right):
                    matrix[i,j],info[i,j]=candidate_distance(network.edges[a.eid],a.offset,
                                                           network.edges[b.eid],b.offset,strategy)
            distances.append(matrix);diagnostics.append(info)
        prepared.append(PreparedTrajectory(traj,layers,distances,diagnostics,strategy.name))
    return prepared


def decode_prepared(problem, network, *, sigma, reverse_tolerance=0.,
                    model_profile='paper_ratio', score_mode='log_product'):
    """Small DP for calibration, without path/geometry construction.

    Empty/disconnected layers fail. M2 selected estimate returns NEEDS_M1;
    caller must reprepare/redecode the ENTIRE trajectory with M1. This helper
    does not implement that production recovery. M3 rejects selected estimates.
    Argmax ties choose the first canonical W9 candidate. No arbitrary floors.
    """
    tol=float(reverse_tolerance)
    if not math.isfinite(tol) or not 0<=tol<=1: raise ValueError('reverse_tolerance outside [0,1]')
    if model_profile=='paper_ratio' and tol: raise ValueError('paper profile has no official tolerance')
    if model_profile not in {'paper_ratio','official_compat'}: raise ValueError('unknown profile')
    if score_mode not in {'paper_sum','log_product'}: raise ValueError('unknown score mode')
    if model_profile=='official_compat' and score_mode!='log_product': raise ValueError('official uses log_product')
    # Validate sigma even when the trajectory has no candidates.
    log_emission_probability(np.array([]),sigma)
    layers=problem.layers
    if any(not layer for layer in layers): return MatchResult('EMPTY_CANDIDATE')
    ep=[log_emission_probability(np.array([c.dist for c in layer]),sigma) for layer in layers]
    scores=ep[0].copy() if score_mode=='log_product' else np.zeros(len(layers[0]))
    back,mats=[],[]
    for n,base in enumerate(problem.distances):
        matrix=base.copy()
        if model_profile=='official_compat' and tol:
            for i,a in enumerate(layers[n]):
                for j,b in enumerate(layers[n+1]):
                    if a.eid==b.eid and 0<a.offset-b.offset<network.edges[a.eid].length*tol:
                        matrix[i,j]=0.
        d=float(np.linalg.norm(problem.trajectory.xy[n+1]-problem.trajectory.xy[n]))
        tp=transition_probability_batch(d,matrix,model_profile=model_profile)
        if score_mode=='log_product':
            with np.errstate(divide='ignore'):
                options=scores[:,None]+np.log(tp)+ep[n+1][None,:]
        else:
            # zero tp is a forbidden transition, not a free zero-weight bridge.
            options=np.where(tp>0,scores[:,None]+tp*np.exp(ep[n+1])[None,:],-np.inf)
        back.append(np.argmax(options,axis=0))
        scores=np.max(options,axis=0)
        mats.append(matrix)
    pos=int(np.argmax(scores))
    if not np.isfinite(scores[pos]): return MatchResult('DISCONNECTED')
    best=float(scores[pos]); chain=[pos]
    for parents in reversed(back):
        pos=int(parents[pos]);chain.append(pos)
    chain.reverse()
    chosen=[layers[n][i] for n,i in enumerate(chain)]
    infos=[problem.diagnostics[n][chain[n],chain[n+1]] for n in range(len(chain)-1)]
    # Scoring distance may be zero under official tolerance, but the geometric
    # route-length proxy must use the original eq.9 route, never that score.
    # A tolerated reverse with no verified exact directed route remains a
    # rejected M3 result; a scoring shortcut cannot certify physical continuity.
    distances=[float(problem.distances[n][chain[n],chain[n+1]]) for n in range(len(chain)-1)]
    kinds=[info['kind'] for info in infos]
    if any(k!='EXACT' for k in kinds):
        return MatchResult('NEEDS_M1' if problem.mode=='M2' else 'ESTIMATED_ROUTE_REJECTED')
    return MatchResult('SUCCESS',chosen,distances,[bool(i['reverse_detected']) for i in infos],kinds,best)


def evaluate_matching(gps_traj: Trajectory, match_result: MatchResult) -> dict:
    """Per-trajectory proxy metrics; raw exact route lengths, not penalized scores.

    mean_offset = mean GPS-to-selected-projection distance, success only;
    length_ratio = sum(route distances)/sum(GPS Euclidean step lengths), null
    for zero GPS length; reverse_ratio = detected reverse steps/(N-1).
    success is 0/1; hard continuity means every selected route is EXACT (no
    turn restrictions or historical-road correctness are implied).
    """
    out=dict(trajectory_id=gps_traj.trajectory_id,dataset=gps_traj.dataset,
             vehicle=gps_traj.vehicle,n_points=len(gps_traj.xy),status=match_result.status,
             success=int(match_result.status=='SUCCESS'),mean_offset=None,
             length_ratio=None,reverse_ratio=None,continuous=False)
    if not out['success']: return out
    n=len(gps_traj.xy)
    if len(match_result.candidates)!=n or any(len(a)!=n-1 for a in
            (match_result.distances_m,match_result.reverse_flags,match_result.kinds)):
        raise ValueError('matching result length differs from trajectory')
    if any(k!='EXACT' for k in match_result.kinds): raise ValueError('successful result contains non-exact route')
    lengths=np.asarray(match_result.distances_m,dtype=float)
    if np.any(~np.isfinite(lengths)) or np.any(lengths<0): raise ValueError('invalid exact route lengths')
    gps=float(np.linalg.norm(np.diff(gps_traj.xy,axis=0),axis=1).sum())
    out.update(mean_offset=float(np.mean([c.dist for c in match_result.candidates])),
               length_ratio=float(lengths.sum()/gps) if gps>0 else None,
               reverse_ratio=float(np.mean(match_result.reverse_flags)),continuous=True)
    return out


def evaluate_grid(prepared, network, *, sigmas, reverse_values=(0.,),
                  model_profile='paper_ratio', score_mode='log_product'):
    rows=[];details=[]
    for sigma in sigmas:
        for tol in reverse_values:
            values=[]
            for p in prepared:
                result=decode_prepared(p,network,sigma=sigma,reverse_tolerance=tol,
                                       model_profile=model_profile,score_mode=score_mode)
                item=evaluate_matching(p.trajectory,result)
                item.update(sigma=float(sigma),reverse_tolerance=float(tol),
                            model_profile=model_profile,score_mode=score_mode,
                            candidate_eids=[c.eid for c in result.candidates])
                values.append(item);details.append(item)
            success=[v for v in values if v['success']]
            row=dict(sigma=float(sigma),reverse_tolerance=float(tol),model_profile=model_profile,
                     score_mode=score_mode,n_trajs=len(values),n_success=len(success),
                     match_rate=len(success)/len(values) if values else 0.)
            for key in ('mean_offset','length_ratio','reverse_ratio'):
                a=[v[key] for v in success if v[key] is not None]
                row[key]=float(np.mean(a)) if a else None
            rows.append(row)
    return pd.DataFrame(rows),details


def calibrate_sigma(trajs: list[Trajectory], network: NetworkData, index: EdgeIndex, *,
                    sigmas: list[float], k: int = 8, radius: float = 300.,
                    metric: str = 'mean_offset', strategy: RouteQueryStrategy | None = None,
                    score_mode: str = 'log_product') -> pd.DataFrame:
    if metric not in {'mean_offset','length_ratio','reverse_ratio','match_rate'}: raise ValueError('unknown proxy')
    p=prepare_trajectories(trajs,network,index,strategy=strategy,k=k,radius=radius)
    return evaluate_grid(p,network,sigmas=sigmas,score_mode=score_mode)[0]


def calibrate_reverse_tolerance(trajs: list[Trajectory], network: NetworkData, index: EdgeIndex, *,
                                values: list[float], sigma: float, metric: str = 'reverse_ratio',
                                strategy: RouteQueryStrategy | None = None,
                                k: int = 8, radius: float = 300.) -> pd.DataFrame:
    if metric not in {'mean_offset','length_ratio','reverse_ratio','match_rate'}: raise ValueError('unknown proxy')
    p=prepare_trajectories(trajs,network,index,strategy=strategy,k=k,radius=radius)
    return evaluate_grid(p,network,sigmas=[sigma],reverse_values=values,model_profile='official_compat')[0]


def split_by_vehicle(trajs, *, seed=20261027, test_fraction=.25):
    """Dataset-stratified vehicle-disjoint freeze; same vehicle never crosses sets."""
    if not 0<test_fraction<1: raise ValueError('test_fraction outside (0,1)')
    rng=np.random.default_rng(seed);train=[];test=[]
    for dataset in sorted({t.dataset for t in trajs}):
        subset=[t for t in trajs if t.dataset==dataset]
        vehicles=sorted({t.vehicle for t in subset})
        if len(vehicles)<2: raise ValueError('need >=2 independent vehicles per dataset')
        order=rng.permutation(len(vehicles));count=min(len(vehicles)-1,max(1,round(len(vehicles)*test_fraction)))
        held={vehicles[i] for i in order[:count]}
        train.extend(t for t in subset if t.vehicle not in held)
        test.extend(t for t in subset if t.vehicle in held)
    return train,test
