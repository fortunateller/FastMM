"""Parameterised W11 self-developed pipeline; exclusive outputs, traceable input.

FMM output subset is id;opath;cpath;mgeom, in mm_writer.cpp header order.
UBODT is the verified W8 manifest directory (not the obsolete planned NPZ).
"""
import argparse
from collections import Counter
import csv
from dataclasses import asdict
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys,time
import numpy as np
import psutil

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'fmm'))
from fmm.io import load_config, read_network, read_trajectories as load_trajectories, ViewerBatchWriter
from fmm.network.graph_builder import build_graph,load_csr
from fmm.spatial import build_edge_index,load_edge_index
from fmm.precompute.ubodt import open_ubodt
from fmm.hmm.transition import RouteQueryStrategy
from fmm.hmm.match import match_trajectory


def process_rss():
    try: return psutil.Process().memory_info().rss
    except (psutil.Error, OSError): return None


def sha(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def save(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('x',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2,allow_nan=False);stream.write('\n')


def read_trajectories(path, *, gps_crs, metric_crs, graph_version, limit=None):
    """Compatibility tuple view of the standard trajectory reader."""
    records = load_trajectories(path, source_crs=gps_crs, metric_crs=metric_crs,
                                graph_version=graph_version, limit=limit)
    return [(t.trajectory_id, t.xy, dict(trajectory_id=t.trajectory_id,
             sources=[asdict(source) for source in t.sources],
             input_crs=gps_crs, output_crs=t.crs)) for t in records]


def serialize(result):
    return dict(traj_id=result.traj_id,matched=result.matched,reason=result.reason,
                score=result.score if np.isfinite(result.score) else None,
                opath=[dict(eid=c.eid,offset=c.offset,dist=c.dist,x=c.x,y=c.y) for c in result.opath],
                cpath=result.cpath,geometry=result.geometry.wkt if result.geometry is not None else None,diag=result.diag)


def write_results(path,results,format):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    if format=='json':save(path,[serialize(r) for r in results]);return
    with path.open('x',encoding='utf-8',newline='') as stream:
        writer=csv.writer(stream,delimiter=';' if format=='fmm' else ',')
        writer.writerow(['id','opath','cpath','mgeom'] if format=='fmm' else ['id','matched','reason','opath','cpath','mgeom'])
        for r in results:
            row=[r.traj_id,','.join(str(c.eid) for c in r.opath),','.join(map(str,r.cpath)),
                 r.geometry.wkt if r.geometry is not None else 'LINESTRING EMPTY']
            if format=='csv':row=[row[0],r.matched,r.reason,*row[1:]]
            writer.writerow(row)


def parser():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', help='Versioned dataset JSON; relative paths use its directory')
    p.add_argument('--network'); p.add_argument('--nodes'); p.add_argument('--attributes')
    p.add_argument('--network-crs', help='Source CRS for network files without CRS metadata')
    p.add_argument('--metric-crs', help='Working projected EPSG CRS in metres')
    p.add_argument('--ubodt'); p.add_argument('--csr'); p.add_argument('--index')
    p.add_argument('--gps'); p.add_argument('--gps-crs')
    p.add_argument('--dataset',default=''); p.add_argument('--title',default='Map matching results')
    p.add_argument('--sample-interval-s',type=float)
    p.add_argument('--synthetic',action='store_true')
    p.add_argument('--viewer-output',help='New viewer batch directory (2–500 points per trajectory)')
    p.add_argument('--k',type=int,default=8);p.add_argument('--r',type=float,default=300.)
    p.add_argument('--sigma',type=float,default=100.)
    p.add_argument('--reverse-tolerance',type=float,default=0.)
    p.add_argument('--model-profile',choices=['paper_ratio','official_compat'],default='paper_ratio')
    p.add_argument('--score-mode',choices=['log_sum','sum_prod','prod'],default='log_sum')
    p.add_argument('--mode',choices=['M1','M2','M3','M4'],default='M4')
    p.add_argument('--delta',type=float,default=3000.)
    p.add_argument('--output',default=str(ROOT/'results'/('match_'+dt.datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'.txt')))
    p.add_argument('--output-format',choices=['fmm','json','csv'],default='fmm')
    p.add_argument('--metrics');p.add_argument('--limit',type=int);p.add_argument('--seed',type=int,default=20261027)
    p.set_defaults(network_fields=None,node_fields=None,trajectory_fields=None)
    return p


def arguments(argv=None):
    p=parser(); initial=p.parse_args(argv)
    if initial.config:
        config=load_config(initial.config)
        n,t,o=config['network'],config['trajectories'],config['output']
        defaults=dict(network=n['edges'],nodes=n.get('nodes'),attributes=n.get('attributes'),
            network_crs=n.get('source_crs'),metric_crs=config['metric_crs'],
            network_fields=n.get('fields'),node_fields=n.get('node_fields'),trajectory_fields=t.get('fields'),
            gps=t.get('path'),gps_crs=t.get('source_crs'),dataset=config.get('dataset',''),
            title=config['viewer'].get('title','Map matching results'),synthetic=t.get('synthetic',False),
            sample_interval_s=t.get('sample_interval_s'))
        defaults.update(config['matching'])
        defaults.update({{'path':'output','format':'output_format','metrics':'metrics','viewer':'viewer_output'}[k]:v for k,v in o.items()})
        p.set_defaults(**defaults)
    args=p.parse_args(argv)
    if not args.network or not args.gps: p.error('--network and --gps are required, directly or through --config')
    if args.mode not in {'M1','M2','M3','M4'}: p.error('Unknown mode')
    if args.mode!='M4' and not args.ubodt: p.error('M1/M2/M3 require --ubodt for this network')
    if args.output_format not in {'fmm','csv','json'}: p.error('Unknown output format')
    return args


def main(argv=None):
    args=arguments(argv);output=Path(args.output).absolute()
    metrics=Path(args.metrics).absolute() if args.metrics else output.parent/'metrics'/('pipeline_run_'+output.stem+'.json')
    detail=metrics.with_name(metrics.stem+'_trajectories.json')
    sidecar=output.with_suffix(output.suffix+'.manifest.json')
    paths=[p.resolve() for p in (output,metrics,detail,sidecar)]
    if len(set(paths))!=len(paths): raise ValueError('Output paths must be distinct')
    for path in paths:
        if path.exists():raise FileExistsError(f'refusing overwrite: {path}')
    start=time.perf_counter();stages={}
    def stage(name):print(name,flush=True);return time.perf_counter()
    t=stage('1/6 load network')
    network=read_network(args.network,args.nodes,attributes=args.attributes or None,
        metric_crs=args.metric_crs,source_crs=args.network_crs,fields=args.network_fields,node_fields=args.node_fields)
    graph=load_csr(args.csr,expected_graph_version=network.manifest.graph_version) if args.csr else build_graph(network,backend='csr')
    stages['network_s']=time.perf_counter()-t
    t=stage('2/6 build/load candidate index')
    index=load_edge_index(args.index,network) if args.index else build_edge_index(network)
    stages['index_s']=time.perf_counter()-t
    store=None
    try:
        t=stage('3/6 load verified UBODT')
        if args.mode!='M4':store=open_ubodt(Path(args.ubodt),graph,cache_bytes=4*1024**2)
        strategy=RouteQueryStrategy(args.mode,store,network,args.delta,graph,args.model_profile,args.reverse_tolerance)
        stages['ubodt_s']=time.perf_counter()-t
        t=stage('4/6 read trajectories')
        records=load_trajectories(args.gps,source_crs=args.gps_crs,metric_crs=f'EPSG:{network.srid}',
            graph_version=network.manifest.graph_version,fields=args.trajectory_fields,limit=args.limit,
            dataset=args.dataset,synthetic=args.synthetic,sample_interval_s=args.sample_interval_s)
        if not records: raise ValueError('No trajectories selected')
        if args.viewer_output and (len(records)>50000 or any(len(t.xy)>500 for t in records)):
            raise ValueError('Viewer export needs at most 50000 trajectories, each with 2–500 points; select segments explicitly')
        writer=ViewerBatchWriter(args.viewer_output,network,title=args.title,parameters=vars(args)) if args.viewer_output else None
        stages['read_s']=time.perf_counter()-t
        t=stage('5/6 match trajectories')
        results=[]; matching_s=0.; viewer_s=0.
        for j,trajectory in enumerate(records):
            match_start=time.perf_counter()
            results.append(match_trajectory(trajectory.xy,trajectory.trajectory_id,network=network,index=index,strategy=strategy,
                sigma=args.sigma,k=args.k,radius=args.r,reverse_tolerance=args.reverse_tolerance,score_mode=args.score_mode))
            matching_s+=time.perf_counter()-match_start
            if writer:
                export_start=time.perf_counter();writer.add(trajectory,results[-1])
                viewer_s+=time.perf_counter()-export_start
            if (j+1)%10==0 or j+1==len(records):print(f'matched {j+1}/{len(records)}',flush=True)
        stages['matching_s']=matching_s
        stages['viewer_export_s']=viewer_s
        t=stage('6/6 write results')
        write_results(output,results,args.output_format)
        save(sidecar,dict(schema_version=1,crs=f'EPSG:{network.srid}',
            graph_version=network.manifest.graph_version,format=args.output_format,output_sha256=sha(output)))
        save(detail,[dict(result=serialize(r),source=dict(trajectory_id=t.trajectory_id,dataset=t.dataset,
            synthetic=t.synthetic,crs=t.crs,sources=[asdict(s) for s in t.sources])) for r,t in zip(results,records)])
        if writer: writer.finish()
        stages['output_s']=time.perf_counter()-t
        points=sum(len(t.xy) for t in records);success=sum(r.matched for r in results)
        sums=Counter()
        for r in results:
            for key in ('candidate_s','projection_s','viterbi_s','cpc_s','geometry_s','ubodt_hits','ubodt_queries','dijkstra_calls','transition_count'):
                sums[key]+=r.diag[key]
        total=time.perf_counter()-start
        report=dict(parameters=vars(args),python=sys.executable,crs=f'EPSG:{network.srid}',
            graph_version=graph.graph_version,csr_version=graph.version,nodes=graph.n_nodes,edges=graph.edge_count,
            total_length_m=float(graph.weights.sum()),trajectories=len(records),successful=success,
            failed=len(records)-success,completion_rate=success/len(records) if records else None,
            points=points,successful_points=sum(len(t.xy) for r,t in zip(results,records) if r.matched),
            seconds_per_point_online=stages['matching_s']/points if points else None,
            total_s=total,stages=stages,stage_fractions={k:v/total for k,v in stages.items()},matching_details=dict(sums),
            ubodt_hit_rate=sums['ubodt_hits']/sums['ubodt_queries'] if sums['ubodt_queries'] else None,
            failure_reasons=dict(Counter(r.reason for r in results if not r.matched)),
            process_rss_at_end=process_rss(),
            input_sha256={str(Path(args.gps).resolve()):sha(args.gps)},
            output_sha256=sha(output),output=str(output),details=str(detail),
            limitation='Completion is not accuracy; RSS is endpoint sample, not peak, or null when unavailable. Projection time is a subset of candidate time. All load/hash/validation time included in total.')
        save(metrics,report);print(json.dumps({k:report[k] for k in ('trajectories','points','successful','completion_rate','total_s','failure_reasons')},ensure_ascii=False),flush=True)
        return report
    finally:
        index.close()
        if store is not None:store.close()


if __name__=='__main__':main()
