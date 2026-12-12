"""Contract tests use invented roads and observations, with no city datasets."""
import dataclasses
import importlib.util
import json
from pathlib import Path
import sys
import threading
import urllib.request

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from pyproj import Transformer
from shapely.geometry import LineString

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'fmm'), str(ROOT), str(ROOT/'road_viewer')]
from fmm.io import load_config, read_network, read_trajectories, ViewerBatchWriter
from fmm.network import NetworkData
from fmm.network.graph_builder import build_graph, save_csr, load_csr
from fmm.spatial import build_edge_index, load_edge_index
from fmm.hmm.match import match_trajectory
from fmm.hmm.transition import RouteQueryStrategy
from fmm.precompute import manifest_for, generate_ubodt_blocks, write_ubodt, open_ubodt
from fmm.trajectory import SourceObservation, Trajectory
from fmm.viz.overlay import to_viewer_v1
from batch_data import validate_payload, BatchStore
from server import RoadStore, Handler, LocalServer
from matching_data import MatchingStore
from scripts.run_pipeline import main, arguments


@pytest.fixture(params=[32648, 32632])
def sample(tmp_path, request):
    srid = request.param
    roads = gpd.GeoDataFrame({'id':[10,20,30], 'source':[1,2,1], 'target':[2,3,2]},
        geometry=[LineString([(500000,3400000),(500100,3400000)]),
                  LineString([(500100,3400000),(500200,3400000)]),
                  LineString([(500000,3400000),(500050,3400020),(500100,3400000)])], crs=srid)
    path = tmp_path/'roads.gpkg'
    roads.to_file(path)
    network = read_network(path)
    points = np.array([[500010.,3400002.],[500080.,3400001.],[500180.,3400003.]])
    trajectory = Trajectory(7,'',points,None,tuple(SourceObservation('points.parquet',record_index=i) for i in range(3)),
                            f'EPSG:{srid}',network.manifest.graph_version,elapsed_s=np.array([0.,3.,6.]))
    return path, network, trajectory


def run_match(network, trajectory, mode='M4', store=None):
    index = build_edge_index(network)
    try:
        return match_trajectory(trajectory.xy,trajectory.trajectory_id,network=network,index=index,
            strategy=RouteQueryStrategy(mode,store,network,3000.),sigma=10.,radius=30.)
    finally:
        index.close()


def test_metric_matching_and_viewer_export(sample, tmp_path):
    _,network,trajectory = sample
    result = run_match(network,trajectory)
    assert result.matched and result.cpath == [10,20]
    payload = to_viewer_v1(trajectory,result,network)
    validate_payload(payload)
    assert payload['metricCrs'] == trajectory.crs
    assert payload['timestamps'] == [None]*3
    assert payload['timeKind'] == 'relative'
    assert payload['summary']['durationS'] == 6
    assert payload['sourceRecords'] == [0,1,2]
    writer = ViewerBatchWriter(tmp_path/'run',network)
    writer.add(trajectory,result)
    writer.finish()
    assert BatchStore().get(tmp_path/'run','7')['pathEdgeIds'] == [10,20]
    with pytest.raises(ValueError): writer.add(trajectory,result)


def test_modes_on_new_network(sample, tmp_path):
    _,network,trajectory = sample
    graph = build_graph(network,backend='csr')
    folder = tmp_path/'ubodt'
    write_ubodt(generate_ubodt_blocks(graph,list(range(graph.n_nodes)),3000.),
                manifest_for(graph,3000.),folder,graph=graph)
    store = open_ubodt(folder,graph,cache_bytes=0)
    try:
        for mode in ['M1','M2','M3','M4']:
            result = run_match(network,trajectory,mode,store if mode!='M4' else None)
            assert result.matched and result.cpath == [10,20]
    finally: store.close()


def test_failure_and_unknown_time(sample):
    _,network,t = sample
    t = dataclasses.replace(t,xy=t.xy+5000,elapsed_s=None)
    result = run_match(network,t)
    assert not result.matched
    payload = to_viewer_v1(t,result,network)
    validate_payload(payload)
    assert payload['timeKind'] == 'unknown' and payload['summary']['durationS'] is None
    assert payload['matchedCoordinates'] == [] and payload['summary']['outsideNetworkPoints'] == 3


def test_wgs84_mapped_network_and_points(sample, tmp_path):
    path,network,t = sample
    edges = gpd.read_file(path).to_crs(4326)
    table = pd.DataFrame({'edge_id':edges.id,'start':edges.source,'end':edges.target,'wkt':edges.geometry.to_wkt()})
    table.to_csv(tmp_path/'edges.csv',index=False)
    fields = {'id':'edge_id','source':'start','target':'end','geometry':'wkt'}
    converted = read_network(tmp_path/'edges.csv',source_crs='EPSG:4326',metric_crs=t.crs,fields=fields)
    assert set(converted.edges) == {10,20,30} and len(converted.nodes)==3
    lon,lat = Transformer.from_crs(t.crs,4326,always_xy=True).transform(t.xy[:,0],t.xy[:,1])
    pd.DataFrame({'trip':[7]*3,'lon':lon,'lat':lat,'seq':[2,1,0]}).to_csv(tmp_path/'points.csv',index=False)
    records = read_trajectories(tmp_path/'points.csv',source_crs='EPSG:4326',metric_crs=t.crs,
        graph_version=network.manifest.graph_version,fields={'id':'trip','x':'lon','y':'lat','sequence':'seq'},sample_interval_s=3)
    np.testing.assert_allclose(records[0].xy,t.xy[::-1],atol=1e-6)
    assert [s.source_line for s in records[0].sources] == [4,3,2]
    with pytest.raises(Exception): read_network(tmp_path/'edges.csv',source_crs='EPSG:4326',fields=fields)
    with pytest.raises(Exception): read_network(path,source_crs='EPSG:4326')


@pytest.mark.parametrize('format', ['csv','parquet','geojson'])
def test_trajectory_formats_and_utc(sample, tmp_path, format):
    _,network,t = sample
    table = pd.DataFrame({'trajectory_id':[7]*3,'x':t.xy[:,0],'y':t.xy[:,1],
                          'timestamp':['2020-01-01T00:00:00Z','2020-01-01T00:00:03Z','2020-01-01T00:00:06Z']})
    path = tmp_path/f'points.{format}'
    if format=='csv': table.to_csv(path,index=False)
    elif format=='parquet': table.to_parquet(path,index=False)
    else: gpd.GeoDataFrame(table,geometry=gpd.points_from_xy(table.x,table.y),crs=t.crs).to_file(path)
    records = read_trajectories(path,source_crs=t.crs,metric_crs=t.crs,graph_version=network.manifest.graph_version)
    result = run_match(network,records[0])
    payload = to_viewer_v1(records[0],result,network)
    validate_payload(payload)
    assert payload['timeKind']=='utc' and payload['timestamps'][0]=='2020-01-01T00:00:00Z'


def test_linestring_csv(sample, tmp_path):
    _,network,t = sample
    pd.DataFrame({'id':[7],'geom':[LineString(t.xy).wkt],'timestamp':['1577836800,1577836803,1577836806']}).to_csv(tmp_path/'line.csv',sep=';',index=False)
    records=read_trajectories(tmp_path/'line.csv',source_crs=t.crs,metric_crs=t.crs,graph_version=network.manifest.graph_version)
    assert [s.point_index for s in records[0].sources] == [0,1,2]
    assert [s.source_line for s in records[0].sources] == [2,2,2]
    assert records[0].elapsed_s.tolist()==[0.,3.,6.]


def test_reject_invalid_observations(sample, tmp_path):
    _,network,t = sample
    with pytest.raises(Exception): dataclasses.replace(t,crs='EPSG:4326')
    with pytest.raises(Exception): dataclasses.replace(t,crs='EPSG:2263')
    with pytest.raises(Exception): dataclasses.replace(t,elapsed_s=np.array([0.,3.,2.]))
    with pytest.raises(Exception): dataclasses.replace(t,sources=tuple(SourceObservation('file') for _ in range(3)))
    for timestamps in [['2020-01-01','2020-01-02','2020-01-03'],[3,2,1]]:
        pd.DataFrame({'id':[7]*3,'x':t.xy[:,0],'y':t.xy[:,1],'timestamp':timestamps}).to_csv(tmp_path/'bad.csv',index=False)
        with pytest.raises(Exception): read_trajectories(tmp_path/'bad.csv',source_crs=t.crs,metric_crs=t.crs,graph_version=network.manifest.graph_version)
    payload = to_viewer_v1(t,run_match(network,t),network)
    payload['metricCrs']='EPSG:4326'
    with pytest.raises(ValueError): validate_payload(payload)


def test_configuration_pipeline_and_http(sample, tmp_path):
    path,network,t=sample
    pd.DataFrame({'id':[7]*3,'x':t.xy[:,0],'y':t.xy[:,1]}).to_csv(tmp_path/'points.csv',index=False)
    config = dict(schema_version=1,dataset='test',metric_crs=t.crs,network={'edges':path.name},
        trajectories={'path':'points.csv','source_crs':t.crs,'sample_interval_s':3},
        matching={'sigma':10,'r':30},output={'path':'match.json','format':'json','viewer':'runs/test'},
        viewer={'title':'Example roads'})
    cfg = tmp_path/'dataset.json'; cfg.write_text(json.dumps(config))
    assert load_config(cfg)['network']['edges']==str(path)
    assert arguments(['--config',str(cfg),'--sigma','12']).sigma == 12
    report = main(['--config',str(cfg)])
    assert report['successful']==1 and report['crs']==t.crs
    assert json.loads((tmp_path/'match.json.manifest.json').read_text())['crs']==t.crs
    with pytest.raises(FileExistsError): main(['--config',str(cfg)])
    store = RoadStore(path)
    store.load()
    assert store.state=='ready' and store.meta['nodeCount']==3
    assert store.meta['sourceSha256']==network.manifest.graph_version
    assert set(store.categories)=={4}
    server = LocalServer(('127.0.0.1',0),Handler)
    server.store=store; server.matches=MatchingStore(tmp_path/'runs')
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f'http://127.0.0.1:{server.server_port}'
        with urllib.request.urlopen(base+'/api/meta') as response:
            import gzip
            meta=json.loads(gzip.decompress(response.read()))
        assert meta['graphVersion']==network.manifest.graph_version
        with urllib.request.urlopen(base+'/api/matches/test/7') as response:
            payload=json.loads(gzip.decompress(response.read()))
        assert payload['networkSha256']==meta['sourceSha256']
    finally:
        server.shutdown();server.server_close();store.worker.shutdown();thread.join()
    config['network']['typo']='bad'; cfg.write_text(json.dumps(config))
    with pytest.raises(ValueError): load_config(cfg)


def test_nodes_attributes_and_cache_binding(sample, tmp_path):
    path,network,t=sample
    edges,nodes=network.to_gdf()
    geographic_nodes=nodes.to_crs(4326)
    pd.DataFrame({'node_id':geographic_nodes.id,'x':geographic_nodes.geometry.x,
                  'y':geographic_nodes.geometry.y}).to_csv(tmp_path/'nodes.csv',index=False)
    pd.DataFrame({'edge_id':edges.id,'u':edges.source,'v':edges.target,
                  'wkt':edges.to_crs(4326).geometry.to_wkt(rounding_precision=12)}).to_csv(tmp_path/'edges.csv',index=False)
    pd.DataFrame({'edge_id':edges.id,'u':edges.source,'v':edges.target,
                  'name':['first','second','parallel']}).to_csv(tmp_path/'attributes.csv',index=False)
    mapped=read_network(tmp_path/'edges.csv',tmp_path/'nodes.csv',source_crs='EPSG:4326',metric_crs=t.crs,
        fields={'id':'edge_id','source':'u','target':'v','geometry':'wkt'},node_fields={'id':'node_id'},attributes=tmp_path/'attributes.csv')
    assert mapped.edges[10].name=='first'
    assert mapped.diagnostics['nodes_inferred'] is False
    graph=build_graph(network,backend='csr')
    save_csr(graph,str(tmp_path/'graph.npz'))
    assert load_csr(str(tmp_path/'graph.npz'),expected_graph_version=network.manifest.graph_version).version==graph.version
    with build_edge_index(network,mode='disk',path=tmp_path/'index'): pass
    with load_edge_index(tmp_path/'index',network) as index: assert index.n_edges==3
    changed=edges.copy()
    changed.loc[0,'geometry']=LineString([(500000,3400000),(500050,3400002),(500100,3400000)])
    changed_network=NetworkData.from_gdf(changed)
    with pytest.raises(Exception): load_csr(str(tmp_path/'graph.npz'),expected_graph_version=changed_network.manifest.graph_version)
    with pytest.raises(Exception): load_edge_index(tmp_path/'index',changed_network)
