"""Architecture §4.6 viewer-v1 bridge; original eid and directed paths retained.

PNG/HTML generation is deliberately not a second display framework. The
existing offline Canvas consumes the exported files, one trajectory at a time.
"""
from __future__ import annotations
from collections.abc import Mapping
import datetime as dt
import hashlib
import json
from pathlib import Path
from numbers import Integral
import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, Point
from shapely.ops import substring
from ..trajectory import Trajectory
from ..types import MatchResult, Network
from ..errors import SchemaError

MAX_GPS_POINTS = 500
MAX_PAYLOAD_BYTES = 2*1024**2
JS_MAX_INTEGER = 2**53-1


def _eid(value):
    if not isinstance(value, Integral) or isinstance(value,(bool,np.bool_)) or abs(value)>JS_MAX_INTEGER:
        raise SchemaError('Viewer v1 requires exact JS-safe integer eid; larger IDs need a new schema')
    return int(value)


def _background(network):
    if network.manifest is None:
        raise SchemaError('A validated network manifest is required')
    return network.manifest.graph_version


def _coordinates(transform, xy):
    if not len(xy):
        return []
    lon,lat = transform.transform(np.asarray(xy)[:,0],np.asarray(xy)[:,1])
    result = np.column_stack([lon,lat])
    if not np.isfinite(result).all() or np.any(np.abs(result[:,0])>180) or np.any(np.abs(result[:,1])>85):
        raise SchemaError('Invalid WGS84 coordinates after conversion')
    return result.tolist()


def to_viewer_v1(trajectory: Trajectory, result: MatchResult, network: Network) -> Mapping[str, object]:
    """Metric results -> WGS84, keeping projection feet separate from road paths."""
    n = len(trajectory.xy)
    if n>MAX_GPS_POINTS:
        raise SchemaError('Select a bounded segment: at most 500 GPS points per response')
    if (trajectory.crs != f'EPSG:{network.srid}' or network.manifest is None or
            trajectory.graph_version != network.manifest.graph_version):
        raise SchemaError('Trajectory/network graph or CRS mismatch')
    if str(result.traj_id) != str(trajectory.trajectory_id):
        raise SchemaError('Result trajectory ID mismatch')
    transform = Transformer.from_crs(network.srid,4326,always_xy=True)
    gps = _coordinates(transform,trajectory.xy)
    feet,edges,errors = [None]*n,[None]*n,[None]*n
    path,matched = [],[]
    length = None
    if result.matched:
        if len(result.opath)!=n or not result.cpath or result.geometry is None or result.reason:
            raise SchemaError('Success requires complete aligned candidates and a road geometry')
        points = []
        for i,c in enumerate(result.opath):
            eid = _eid(c.eid)
            if c.point_id != i or c.graph_version != trajectory.graph_version or eid not in network.edges:
                raise SchemaError('Candidate index, version or eid differs')
            edge = network.edges[eid]
            if not np.isfinite([c.offset,c.dist,c.x,c.y]).all() or c.dist<0 or not 0<=c.offset<=edge.length+1e-7:
                raise SchemaError('Invalid candidate offset or coordinates')
            foot = edge.geometry.interpolate(min(c.offset,edge.length))
            error = float(np.linalg.norm(trajectory.xy[i]-[c.x,c.y]))
            if foot.distance(Point(c.x,c.y))>1e-5 or abs(error-c.dist)>1e-5:
                raise SchemaError('Projection geometry/error not aligned with GPS')
            points.append([c.x,c.y]); edges[i]=eid; errors[i]=error
        path = [_eid(eid) for eid in result.cpath]
        if path[0]!=edges[0] or path[-1]!=edges[-1] or any(eid not in network.edges for eid in path):
            raise SchemaError('Full path endpoint/eid mismatch')
        for a,b in zip(path,path[1:]):
            if network.edges[a].target != network.edges[b].source:
                raise SchemaError('Directed path topology discontinuity')
        lines = [network.edges[eid].geometry for eid in path]
        if len(lines)==1:
            pieces = [substring(lines[0],result.opath[0].offset,result.opath[-1].offset)]
        else:
            pieces = [substring(lines[0],result.opath[0].offset,lines[0].length),*lines[1:-1],
                      substring(lines[-1],0,result.opath[-1].offset)]
        coords = []
        for piece in pieces:
            vertices = list(piece.coords)
            if coords and np.linalg.norm(np.asarray(coords[-1])-vertices[0])>1e-5:
                raise SchemaError('Road geometry continuity mismatch')
            coords.extend(vertices if not coords else vertices[1:])
        if len(coords)==1:
            coords.append(coords[0])
        expected = LineString(coords)
        if result.geometry.geom_type!='LineString' or not result.geometry.equals_exact(expected,1e-5):
            raise SchemaError('Result geometry is not the clipped directed road path')
        feet = _coordinates(transform,points)
        matched = _coordinates(transform,np.asarray(result.geometry.coords))
        length = float(result.geometry.length)
    elif result.cpath or result.geometry is not None or not result.reason:
        raise SchemaError('Failure must retain a reason and no fake complete road path')
    union = gps+matched+[p for p in feet if p is not None]
    timestamps = [None]*n
    if trajectory.utc_us is not None:
        try:
            epoch = dt.datetime(1970,1,1,tzinfo=dt.timezone.utc)
            timestamps = [(epoch+dt.timedelta(microseconds=int(t))).isoformat().replace('+00:00','Z') for t in trajectory.utc_us]
        except OverflowError as error:
            raise SchemaError('UTC timestamp out of supported range') from error
    elapsed = trajectory.elapsed_s
    if elapsed is None and trajectory.utc_us is not None:
        elapsed = np.array([(int(t)-int(trajectory.utc_us[0]))/1e6 for t in trajectory.utc_us])
    xmin = min(e.geometry.bounds[0] for e in network.edges.values())
    ymin = min(e.geometry.bounds[1] for e in network.edges.values())
    xmax = max(e.geometry.bounds[2] for e in network.edges.values())
    ymax = max(e.geometry.bounds[3] for e in network.edges.values())
    outside = sum(not (xmin-1e-6<=x<=xmax+1e-6 and ymin-1e-6<=y<=ymax+1e-6) for x,y in trajectory.xy)
    payload = dict(apiVersion=1,trajectoryId=str(trajectory.trajectory_id),vehicleId=trajectory.vehicle_id,
        crs='EPSG:4326',metricCrs=f'EPSG:{network.srid}',graphVersion=trajectory.graph_version,
        networkSha256=_background(network),matched=bool(result.matched),reason=result.reason,
        synthetic=trajectory.synthetic,dataset=trajectory.dataset,gpsCoordinates=gps,
        matchedCoordinates=matched,projectedCoordinates=feet,pointEdgeIds=edges,pathEdgeIds=path,
        errorsM=errors,timestamps=timestamps,sourceLines=[None if s.source_line is None else int(s.source_line) for s in trajectory.sources],
        sourceFiles=[s.source_file for s in trajectory.sources],
        sourceRecords=[None if s.record_index is None else int(s.record_index) for s in trajectory.sources],sourcePointIndices=[None if s.point_index is None else int(s.point_index) for s in trajectory.sources],
        elapsedSeconds=[None]*n if elapsed is None else elapsed.tolist(),
        timeKind='utc' if trajectory.utc_us is not None else 'relative' if elapsed is not None else 'unknown',
        bounds=[min(c[0] for c in union),min(c[1] for c in union),max(c[0] for c in union),max(c[1] for c in union)],
        summary=dict(pointCount=n,completedPointCount=n if result.matched else 0,edgeCount=len(path),
            lengthM=length,meanErrorM=float(np.mean(errors)) if result.matched else None,
            maxErrorM=max(errors) if result.matched else None,completionRatio=1. if result.matched else 0.,
            durationS=None if elapsed is None else float(elapsed[-1]-elapsed[0]),
            outsideNetworkPoints=outside,accuracy=None),parameters={},properties={})
    if len(json.dumps(payload,ensure_ascii=False,allow_nan=False).encode('utf-8'))>MAX_PAYLOAD_BYTES:
        raise SchemaError('Viewer payload exceeds 2 MiB; choose a shorter segment')
    return payload


def export_overlay(payload: Mapping[str, object], out: Path) -> Path:
    """Exclusively write payload/GeoJSON/provenance manifest into a new directory."""
    if payload.get('apiVersion')!=1 or payload.get('crs')!='EPSG:4326':
        raise SchemaError('Expected viewer-v1 WGS84 payload')
    encoded = json.dumps(dict(payload),ensure_ascii=False,separators=(',',':'),allow_nan=False).encode('utf-8')
    if len(encoded)>MAX_PAYLOAD_BYTES:
        raise SchemaError('Viewer payload exceeds 2 MiB')
    out = Path(out)
    out.mkdir(parents=True,exist_ok=False)
    (out/'payload.json').write_bytes(encoded)
    features = []
    def feature(kind, geometry, **extra):
        features.append(dict(type='Feature',properties=dict(kind=kind,trajectoryId=payload['trajectoryId'],
                        synthetic=payload['synthetic'],**extra),geometry=geometry))
    feature('gps',dict(type='LineString',coordinates=payload['gpsCoordinates']))
    if payload['matched']:
        feature('matched',dict(type='LineString',coordinates=payload['matchedCoordinates']))
    for i,coordinate in enumerate(payload['projectedCoordinates']):
        if coordinate is not None:
            feature('projected',dict(type='Point',coordinates=coordinate),pointIndex=i,eid=payload['pointEdgeIds'][i])
    target = out/'overlay_wgs84.geojson'
    target.write_text(json.dumps(dict(type='FeatureCollection',features=features),ensure_ascii=False,allow_nan=False),encoding='utf-8')
    manifest = dict(schema='viewer-overlay-v1',crs='EPSG:4326',graphVersion=payload['graphVersion'],
        networkSha256=payload['networkSha256'],source=payload.get('properties',{}),
        files={name:hashlib.sha256((out/name).read_bytes()).hexdigest() for name in ('payload.json','overlay_wgs84.geojson')})
    (out/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    return target
