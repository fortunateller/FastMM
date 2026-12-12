"""Reproducible, exclusive-output preparation of the supplied Shenzhen GPS data.

Run with the project Python environment after installing osmium>=4.3.
Raw inputs are read only. Publish the dataset only after all checks pass.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import time
import uuid

import geopandas as gpd
import numpy as np
import pandas as pd
from pyproj import Transformer
import pyogrio
import shapely
from shapely.geometry import LineString, Point

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'fmm'))
from fmm.io import load_config, read_network, read_trajectories, ViewerBatchWriter
from fmm.network.graph_builder import build_graph
from fmm.spatial import build_edge_index
from fmm.hmm.match import match_trajectory
from fmm.hmm.transition import RouteQueryStrategy

METRIC_CRS = 'EPSG:32650'
SEED = 20261212
HIGHWAYS = {
    'motorway', 'motorway_link', 'trunk', 'trunk_link', 'primary', 'primary_link',
    'secondary', 'secondary_link', 'tertiary', 'tertiary_link', 'residential',
    'unclassified', 'living_street', 'service', 'road', 'busway',
}
TO_METRIC = Transformer.from_crs(4326, 32650, always_xy=True)
MAX_POINTS = 500
MAX_BATCH_POINTS = 100_000
MAX_BATCH_TRAJECTORIES = 1_000


def log(message):
    print(f'[{datetime.now(timezone.utc).isoformat(timespec="seconds")}] {message}', flush=True)


def write_json(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def inventory(root):
    return {p.relative_to(root).as_posix(): {
        'bytes': p.stat().st_size, 'mtime_ns': p.stat().st_mtime_ns,
        'sha256': sha256(p),
    } for p in sorted(root.rglob('*')) if p.is_file()}


def directory_inventory(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_dir())


@dataclass
class RawWay:
    osmid: int
    refs: tuple[int, ...]
    coordinates: tuple[tuple[float, float], ...]
    tags: dict[str, str]


def road_directions(tags):
    """Return OSM reference-order directions; unresolved time dependence is rejected."""
    if any(k in tags for k in ('oneway:conditional', 'oneway:motor_vehicle:conditional')):
        raise ValueError('conditional_direction')
    value = tags.get('oneway:motor_vehicle', tags.get('oneway', '')).lower().strip()
    if value in ('yes', 'true', '1'):
        return (1,)
    if value in ('-1', 'reverse'):
        return (-1,)
    if value in ('no', 'false', '0'):
        return (1, -1)
    if value:
        raise ValueError('unresolved_oneway_' + value)
    if tags.get('highway') in ('motorway', 'motorway_link') or tags.get('junction') in ('roundabout', 'circular'):
        return (1,)
    return (1, -1)


def expand_ways(ways, boundary):
    """Split at shared/repeated OSM references, never at planar intersections."""
    uses = Counter(ref for way in ways for ref in set(way.refs))
    rows, rejected = [], []
    for way in sorted(ways, key=lambda w: w.osmid):
        try:
            directions = road_directions(way.tags)
        except ValueError as exc:
            rejected.append({'osmid': way.osmid, 'reason': str(exc),
                             'tags': json.dumps(way.tags, ensure_ascii=False, sort_keys=True)})
            continue
        repeats = Counter(way.refs)
        cuts = [0] + [i for i in range(1, len(way.refs)-1)
                      if uses[way.refs[i]] > 1 or repeats[way.refs[i]] > 1] + [len(way.refs)-1]
        for segment, (a, b) in enumerate(zip(cuts, cuts[1:])):
            geometry = LineString(way.coordinates[a:b+1])
            if not geometry.is_valid or geometry.is_empty or not np.isfinite(shapely.get_coordinates(geometry)).all() or geometry.length == 0:
                rejected.append({'osmid': way.osmid, 'segment': segment, 'reason': 'invalid_or_zero_length_segment'})
                continue
            if not geometry.intersects(boundary):
                continue
            for direction in directions:
                coords = list(geometry.coords) if direction == 1 else list(geometry.coords)[::-1]
                rows.append({
                    'id': len(rows)+1,
                    'source': way.refs[a] if direction == 1 else way.refs[b],
                    'target': way.refs[b] if direction == 1 else way.refs[a],
                    'geometry': LineString(coords), 'osmid': way.osmid,
                    'osm_segment': segment, 'osm_direction': direction,
                    'name': way.tags.get('name', ''), 'highway': way.tags['highway'],
                    'oneway': 'yes' if len(directions) == 1 else 'no',
                    'raw_oneway': way.tags.get('oneway', ''),
                    'osm_tags': json.dumps(way.tags, ensure_ascii=False, sort_keys=True),
                })
    return rows, rejected


def prepare_network(raw_root, destination):
    import osmium
    pbf = raw_root/'guangdong-latest.osm.pbf'
    log('读取深圳行政边界')
    borders = pyogrio.read_dataframe(pbf, layer='multipolygons',
                                    where="osm_id = '3464353'")
    if len(borders) != 1 or borders.iloc[0]['name'] != '深圳市' or borders.iloc[0]['boundary'] != 'administrative':
        raise ValueError('Expected Shenzhen administrative relation 3464353')
    boundary = borders.geometry.iloc[0]
    if boundary.is_empty or not boundary.is_valid:
        raise ValueError('Invalid Shenzhen boundary')
    destination.mkdir()
    gpd.GeoDataFrame({'osm_relation_id': [3464353], 'name': ['深圳市']},
                     geometry=[boundary], crs=4326).to_file(destination/'boundary.geojson', driver='GeoJSON')

    class Collector(osmium.SimpleHandler):
        def __init__(self):
            super().__init__()
            self.ways = []
            self.counts = Counter()
            self.rejected = []

        def way(self, way):
            highway = way.tags.get('highway')
            if highway is None:
                return
            self.counts['all_highway_ways'] += 1
            if highway not in HIGHWAYS:
                self.counts['excluded_highway_' + highway] += 1
                return
            if len(way.nodes) < 2 or any(not n.location.valid() for n in way.nodes):
                self.rejected.append({'osmid': int(way.id), 'reason': 'missing_node_location_or_too_few_nodes'})
                return
            coords = tuple((n.lon, n.lat) for n in way.nodes)
            xs, ys = zip(*coords)
            minx, miny, maxx, maxy = boundary.bounds
            if max(xs) < minx or min(xs) > maxx or max(ys) < miny or min(ys) > maxy:
                return
            if not LineString(coords).intersects(boundary):
                return
            self.ways.append(RawWay(int(way.id), tuple(int(n.ref) for n in way.nodes),
                                   coords, dict(way.tags)))

    log('解析 OSM 节点引用和机动车道路')
    collector = Collector()
    collector.apply_file(str(pbf), locations=True, idx='flex_mem')
    rows, rejected = expand_ways(collector.ways, boundary)
    edges = gpd.GeoDataFrame(rows, geometry='geometry', crs=4326)
    for column in ('id', 'source', 'target', 'osmid', 'osm_segment', 'osm_direction'):
        edges[column] = edges[column].astype('int64')
    node_locations = {}
    for row in rows:
        for nid, xy in ((row['source'], row['geometry'].coords[0]),
                        (row['target'], row['geometry'].coords[-1])):
            if nid in node_locations and node_locations[nid] != xy:
                raise ValueError(f'Conflicting OSM coordinates for node {nid}')
            node_locations[nid] = xy
    nodes = gpd.GeoDataFrame({'id': np.array(sorted(node_locations), dtype='int64')},
                            geometry=[Point(node_locations[nid]) for nid in sorted(node_locations)], crs=4326)
    edges = edges.to_crs(METRIC_CRS)
    nodes = nodes.to_crs(METRIC_CRS)
    edges['length_m'] = edges.geometry.length
    nodes['x'], nodes['y'] = nodes.geometry.x, nodes.geometry.y
    edges.to_parquet(destination/'edges.parquet', index=False, compression='zstd')
    nodes.to_parquet(destination/'nodes.parquet', index=False, compression='zstd')
    pd.DataFrame(collector.rejected + rejected, columns=['osmid', 'segment', 'reason', 'tags']).to_parquet(
        destination/'excluded.parquet', index=False, compression='zstd')
    with osmium.io.Reader(str(pbf)) as reader:
        snapshot = reader.header().get('osmosis_replication_timestamp')
    report = {'source_crs': 'EPSG:4326', 'metric_crs': METRIC_CRS,
              'snapshot_utc': snapshot, 'boundary_relation_id': 3464353,
              'boundary_policy': 'Keep complete shared-node road segments intersecting the exact boundary',
              'highway_allowlist': sorted(HIGHWAYS), 'source_counts': dict(collector.counts),
              'intersecting_motor_ways': len(collector.ways), 'directed_edges': len(edges),
              'nodes': len(nodes), 'excluded_records': len(collector.rejected) + len(rejected),
              'excluded_reasons': dict(Counter(r['reason'] for r in collector.rejected + rejected)),
              'access_policy': 'Union of motor and bus roads; raw access tags retained. The matcher does not enforce modal, conditional or turn restrictions.'}
    return boundary, edges, report


def read_raw(raw_root, kind):
    parts = []
    paths = [raw_root/'guang.csv'] if kind == 'taxi' else sorted((raw_root/'Bus GPS').iterdir())
    for path in paths:
        if not path.is_file():
            continue
        if kind == 'taxi':
            d = pd.read_csv(path, dtype='string', keep_default_na=False, skip_blank_lines=False)
            if d.columns.tolist() != ['id', 'lat', 'lon', 'time', 'speed']:
                raise ValueError('Unexpected taxi columns')
            d = d.rename(columns={'id': 'raw_vehicle_id', 'lat': 'raw_coordinate_1',
                                  'lon': 'raw_coordinate_2', 'time': 'raw_time', 'speed': 'raw_speed'})
            d['raw_route'] = ''
            first_line = 2
        else:
            d = pd.read_csv(path, header=None,
                            names=['raw_vehicle_id', 'raw_time', 'raw_route', 'raw_coordinate_1', 'raw_coordinate_2'],
                            dtype='string', keep_default_na=False, skip_blank_lines=False)
            d['raw_speed'] = ''
            first_line = 1
        # These supplied CSVs contain one physical line per record. Fail explicitly
        # if that changes rather than silently assigning incorrect source lines.
        with path.open('rb') as stream:
            physical_lines = sum(1 for _ in stream)
        if physical_lines != len(d) + first_line-1:
            raise ValueError(f'Non one-line CSV records in {path}; source alignment needs review')
        d['raw_source_file'] = path.relative_to(raw_root).as_posix()
        d['raw_source_line'] = np.arange(first_line, first_line+len(d), dtype='int64')
        parts.append(d)
    result = pd.concat(parts, ignore_index=True)
    result['longitude'] = pd.to_numeric(result.raw_coordinate_1, errors='coerce').astype('float64')
    result['latitude'] = pd.to_numeric(result.raw_coordinate_2, errors='coerce').astype('float64')
    result['vehicle_id'] = kind + ':' + result.raw_vehicle_id
    return result


def gcj_forward(lon, lat):
    """Standard GCJ transform, used only for hypothesis diagnostics in China."""
    pi = np.pi
    xx, yy = lon-105, lat-35
    dl = -100 + 2*xx + 3*yy + .2*yy*yy + .1*xx*yy + .2*np.sqrt(np.abs(xx))
    dl += (20*np.sin(6*xx*pi)+20*np.sin(2*xx*pi))*2/3
    dl += (20*np.sin(yy*pi)+40*np.sin(yy*pi/3))*2/3
    dl += (160*np.sin(yy*pi/12)+320*np.sin(yy*pi/30))*2/3
    dn = 300+xx+2*yy+.1*xx*xx+.1*xx*yy+.1*np.sqrt(np.abs(xx))
    dn += (20*np.sin(6*xx*pi)+20*np.sin(2*xx*pi))*2/3
    dn += (20*np.sin(xx*pi)+40*np.sin(xx*pi/3))*2/3
    dn += (150*np.sin(xx*pi/12)+300*np.sin(xx*pi/30))*2/3
    rad = lat*pi/180
    magic = 1-.00669342162296594323*np.sin(rad)**2
    sm = np.sqrt(magic)
    return (lon+dn*180/(6378245/sm*np.cos(rad)*pi),
            lat+dl*180/((6378245*(1-.00669342162296594323))/(magic*sm)*pi))


def gcj_inverse(lon, lat):
    x, y = lon.copy(), lat.copy()
    for _ in range(4):
        fx, fy = gcj_forward(x, y)
        x -= fx-lon
        y -= fy-lat
    return x, y


def bd_inverse(lon, lat):
    x, y = lon-.0065, lat-.006
    z = np.sqrt(x*x+y*y)-.00002*np.sin(y*np.pi*3000/180)
    theta = np.arctan2(y, x)-.000003*np.cos(x*np.pi*3000/180)
    return gcj_inverse(z*np.cos(theta), z*np.sin(theta))


def diagnose_coordinates(frame, kind, edges):
    d = frame.loc[frame.longitude.between(113.7, 114.65) & frame.latitude.between(22.4, 22.87)]
    if kind == 'taxi':
        d = d.loc[pd.to_numeric(d.raw_speed, errors='coerce').gt(5)]
    else:
        d = d.loc[d.raw_time.str.startswith('2013-10-22')].sort_values(['vehicle_id', 'raw_time'], kind='stable')
        moving = (d.longitude.diff().abs()+d.latitude.diff().abs()).gt(.0002) & d.vehicle_id.eq(d.vehicle_id.shift())
        d = d.loc[moving]
    d = d.drop_duplicates(['longitude', 'latitude'])
    sample = d.sample(n=min(12000, len(d)), random_state=SEED)
    if len(sample) < 1000:
        raise ValueError('Insufficient moving observations for coordinate diagnosis')
    lon, lat = sample.longitude.to_numpy(), sample.latitude.to_numpy()
    tree = shapely.STRtree(edges.geometry.to_numpy())
    distances, report = {}, {}
    for label, convert in [('wgs84', lambda x,y: (x,y)), ('gcj02', gcj_inverse), ('bd09', bd_inverse)]:
        x, y = TO_METRIC.transform(*convert(lon, lat))
        _, dist = tree.query_nearest(shapely.points(x, y), return_distance=True, all_matches=False)
        distances[label] = dist
        report[label] = {'distance_m_quantiles': {str(q): float(np.quantile(dist, q)) for q in (.1,.25,.5,.75,.9,.95)},
                         'within_20m': float((dist <= 20).mean()), 'within_50m': float((dist <= 50).mean())}
    table = pd.DataFrame({**distances, 'gx': np.floor(lon/.02), 'gy': np.floor(lat/.02)})
    grouped = table.groupby(['gx', 'gy'])
    spatial = grouped[['wgs84', 'gcj02', 'bd09']].median().loc[grouped.size().ge(20)]
    winners = spatial.idxmin(axis=1).value_counts().to_dict()
    medians = sorted((np.median(values), name) for name, values in distances.items())
    if (medians[0][1] != 'wgs84' or medians[1][0] < 2*medians[0][0]
            or len(spatial) < 10 or winners.get('wgs84', 0)/len(spatial) < .8):
        raise ValueError(f'Coordinate evidence does not support the planned WGS84 interpretation: {report}')
    return {'sample_size': len(sample), 'seed': SEED, 'hypotheses': report,
            'spatial_cells_min_points': 20, 'spatial_cell_degrees': .02,
            'spatial_cells': len(spatial), 'spatial_winners': winners,
            'selected_interpretation': 'EPSG:4326', 'status': 'inferred_from_alignment_not_confirmed_by_source_metadata',
            'correction_applied': False,
            'caveat': 'Road alignment supports the interpretation; it is not proof of the original CRS or GPS accuracy.'}


def timestamp_columns(frame, kind):
    if kind == 'bus':
        year_ok = frame.raw_time.str.startswith('2013-')
        stamps = pd.to_datetime(frame.raw_time.where(year_ok), format='%Y-%m-%d %H:%M:%S', errors='coerce')
        stamps = stamps.dt.tz_localize('Asia/Shanghai').dt.tz_convert('UTC')
        dates = stamps.dt.tz_convert('Asia/Shanghai').dt.strftime('%Y-%m-%d')
    else:
        year_ok = pd.Series(True, index=frame.index)
        stamps = pd.to_datetime(frame.raw_time, format='ISO8601', errors='coerce', utc=True)
        # The supplied taxi data explicitly uses Z. Do not silently assign a
        # timezone to any future naive ISO text passed through this adapter.
        explicit = frame.raw_time.str.contains(r'(?:Z|[+-]\d{2}:\d{2})$', regex=True)
        stamps = stamps.where(explicit)
        dates = stamps.dt.strftime('%Y-%m-%d')
    return stamps, dates, year_ok


def chunk_ranges(size, maximum=MAX_POINTS):
    if maximum < 2:
        raise ValueError('maximum must be at least 2')
    start = 0
    while size-start >= 2:
        stop = min(start+maximum, size)
        yield start, stop
        if stop == size:
            break
        start = stop-1


def batch_config(kind, stem):
    return {'schema_version': 1, 'dataset': 'shenzhen_'+kind, 'metric_crs': METRIC_CRS,
            'network': {'edges': '../../road_network/edges.parquet', 'nodes': '../../road_network/nodes.parquet', 'source_crs': METRIC_CRS},
            'trajectories': {'path': stem+'.parquet', 'source_crs': METRIC_CRS, 'synthetic': False},
            'matching': {'mode': 'M4', 'r': 50, 'sigma': 10, 'k': 8},
            'output': {'path': f'../../../results/shenzhen_{kind}_{stem}/match.csv', 'format': 'csv',
                       'viewer': f'../../../results/viewer/shenzhen_{kind}_{stem}'},
            'viewer': {'title': f'Shenzhen {kind} {stem}',
                       'attribution': 'OpenStreetMap contributors; GPS source files supplied by user (see dataset README).'}}


def clean_mode(frame, kind, boundary, destination, next_id=1, next_segment=1):
    destination.mkdir(parents=True)
    shapely.prepare(boundary)
    n = len(frame)
    reasons = np.full(n, '', dtype=object)

    def reject(mask, reason):
        mask = np.asarray(mask, dtype=bool) & (reasons == '')
        reasons[mask] = reason

    stamps, dates, year_ok = timestamp_columns(frame, kind)
    reject(~year_ok, 'outside_2013_bus_year')
    reject(stamps.isna(), 'invalid_or_timezone_missing_timestamp')
    reject(frame.raw_vehicle_id.isna() | frame.raw_vehicle_id.eq(''), 'missing_vehicle_id')
    valid_xy = np.isfinite(frame.longitude) & np.isfinite(frame.latitude) & frame.longitude.between(-180,180) & frame.latitude.between(-90,90)
    valid_xy &= ~((frame.longitude == 0) & (frame.latitude == 0))
    reject(~valid_xy, 'invalid_coordinate')
    covered = np.zeros(n, dtype=bool)
    valid_indices = np.flatnonzero(valid_xy.to_numpy())
    for start in range(0, len(valid_indices), 200_000):
        selected = valid_indices[start:start+200_000]
        covered[selected] = shapely.covers(boundary, shapely.points(frame.longitude.iloc[selected].to_numpy(), frame.latitude.iloc[selected].to_numpy()))
    reject(~covered, 'outside_shenzhen_boundary')
    frame['utc_us'] = stamps.dt.as_unit('us').astype('int64')
    frame['date'] = dates
    frame['timestamp'] = stamps.dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    frame['x'], frame['y'] = np.nan, np.nan
    eligible = np.flatnonzero(reasons == '')
    frame.loc[eligible, 'x'], frame.loc[eligible, 'y'] = TO_METRIC.transform(
        frame.longitude.iloc[eligible].to_numpy(), frame.latitude.iloc[eligible].to_numpy())
    d = frame.loc[eligible]
    duplicate = d.duplicated(['vehicle_id', 'utc_us', 'longitude', 'latitude'])
    reject(frame.index.isin(d.index[duplicate]), 'duplicate_observation')
    d = frame.loc[reasons == '']
    conflict = d.duplicated(['vehicle_id', 'utc_us'], keep=False)
    reject(frame.index.isin(d.index[conflict]), 'conflicting_position_at_same_time')

    # A located quarantined observation is a continuity barrier. Exact duplicates
    # are the sole exception; an unparseable time cannot be placed chronologically.
    ordered = frame.loc[stamps.notna()].sort_values(['vehicle_id', 'utc_us', 'raw_source_file', 'raw_source_line'], kind='stable')
    bad = (reasons[ordered.index] != '') & (reasons[ordered.index] != 'duplicate_observation')
    ordered = ordered.assign(_barrier=np.cumsum(bad))
    d = ordered.loc[reasons[ordered.index] == ''].copy()
    prev = d[['utc_us', 'x', 'y', 'vehicle_id', 'date', 'raw_route', '_barrier']].shift()
    delta_s = (d.utc_us-prev.utc_us)/1e6
    speed = np.hypot(d.x-prev.x, d.y-prev.y)/delta_s*3.6
    break_masks = {
        'vehicle': d.vehicle_id.ne(prev.vehicle_id).fillna(True).to_numpy(dtype=bool),
        'date': d.date.ne(prev.date).fillna(True).to_numpy(dtype=bool),
        'route': d.raw_route.ne(prev.raw_route).fillna(True).to_numpy(dtype=bool),
        'quarantine_barrier': d._barrier.ne(prev._barrier).to_numpy(),
        'gap_gt_300s': delta_s.gt(300).to_numpy(),
        'speed_gt_150kmh': speed.gt(150).to_numpy(),
    }
    starts_mask = np.logical_or.reduce(list(break_masks.values()))
    if len(d):
        starts_mask[0] = True
    starts = np.flatnonzero(starts_mask)
    stops = np.r_[starts[1:], len(d)]
    retained = np.zeros(n, dtype=bool)
    pending, index_rows, batches = [], [], []
    pending_points = 0
    fields = ['id', 'sequence', 'x', 'y', 'timestamp', 'vehicle_id', 'parent_segment_id', 'date',
              'raw_source_file', 'raw_source_line', 'raw_vehicle_id', 'raw_time',
              'raw_coordinate_1', 'raw_coordinate_2', 'raw_speed', 'raw_route']

    def flush():
        nonlocal pending, pending_points
        if not pending:
            return
        stem = f'part-{len(batches)+1:05d}'
        out = pd.concat(pending, ignore_index=True)[fields]
        out.to_parquet(destination/(stem+'.parquet'), index=False, compression='zstd')
        write_json(destination/(stem+'.json'), batch_config(kind, stem))
        batches.append({'file': stem+'.parquet', 'config': stem+'.json',
                        'points': len(out), 'trajectories': len(pending),
                        'first_id': int(out.id.iloc[0]), 'last_id': int(out.id.iloc[-1])})
        pending, pending_points = [], 0

    for start, stop in zip(starts, stops):
        segment = d.iloc[start:stop]
        segment_id = next_segment
        next_segment += 1
        if len(segment) < 2:
            reasons[segment.index] = 'singleton_after_segmentation'
            continue
        retained[segment.index] = True
        split_reason = '|'.join(k for k,v in break_masks.items() if v[start])
        for a, b in chunk_ranges(len(segment)):
            chunk = segment.iloc[a:b].copy()
            if pending and (pending_points+len(chunk) > MAX_BATCH_POINTS or len(pending) >= MAX_BATCH_TRAJECTORIES):
                flush()
            stem = f'part-{len(batches)+1:05d}'
            chunk['id'] = np.int64(next_id)
            chunk['sequence'] = np.arange(len(chunk), dtype='int64')
            chunk['parent_segment_id'] = np.int64(segment_id)
            index_rows.append({'id': next_id, 'parent_segment_id': segment_id,
                               'vehicle_id': str(chunk.vehicle_id.iloc[0]), 'raw_route': str(chunk.raw_route.iloc[0]),
                               'date': str(chunk.date.iloc[0]), 'points': len(chunk), 'batch': stem+'.parquet',
                               'start_utc': chunk.timestamp.iloc[0], 'end_utc': chunk.timestamp.iloc[-1],
                               'split_reason': split_reason if a == 0 else 'point_limit_with_shared_boundary',
                               'first_source_file': chunk.raw_source_file.iloc[0], 'first_source_line': int(chunk.raw_source_line.iloc[0]),
                               'last_source_file': chunk.raw_source_file.iloc[-1], 'last_source_line': int(chunk.raw_source_line.iloc[-1])})
            next_id += 1
            pending.append(chunk)
            pending_points += len(chunk)
    flush()
    if not np.array_equal(retained, reasons == ''):
        raise AssertionError('Every raw row must be retained or have one exclusion reason')
    excluded = frame.loc[~retained, ['raw_source_file', 'raw_source_line', 'raw_vehicle_id', 'raw_time',
                                   'raw_coordinate_1', 'raw_coordinate_2', 'raw_speed', 'raw_route']].copy()
    excluded['reason'] = reasons[~retained]
    excluded.to_parquet(destination/'excluded.parquet', index=False, compression='zstd')
    pd.DataFrame(index_rows).to_parquet(destination/'index.parquet', index=False, compression='zstd')
    counts = dict(Counter(reasons[~retained]))
    written = sum(b['points'] for b in batches)
    report = {'raw_records': n, 'retained_unique_records': int(retained.sum()),
              'excluded_records': len(excluded), 'excluded_reasons': counts,
              'written_points_including_shared_boundaries': written,
              'shared_boundary_extra_occurrences': written-int(retained.sum()),
              'trajectories': len(index_rows), 'batches': batches,
              'date_counts_raw': frame.raw_time.str.slice(0,10).value_counts().sort_index().to_dict(),
              'retained_dates': sorted({row['date'] for row in index_rows}),
              'source_timezone': 'UTC_explicit_in_source' if kind == 'taxi' else 'Asia/Shanghai',
              'gap_s': 300, 'max_step_speed_kmh': 150, 'segment_points': [2,500]}
    log(f'{kind}: 原始 {n:,}；保留 {int(retained.sum()):,}；轨迹 {len(index_rows):,}；批次 {len(batches)}')
    return report, next_id, next_segment


def published_trajectory_sources(trajectory, staging_root, published_root):
    """Viewer provenance must point at the delivered files after atomic rename."""
    return replace(trajectory, sources=tuple(
        replace(source, source_file=str(published_root/Path(source.source_file).relative_to(staging_root)))
        for source in trajectory.sources))


def validate_dataset(root, network, mode_reports, published_root):
    from scipy.sparse.csgraph import connected_components
    from scipy.sparse import csr_matrix
    graph = build_graph(network, backend='csr')
    node_map = {nid:i for i,nid in enumerate(network.nodes)}
    s = [node_map[e.source] for e in network.edges.values()]
    t = [node_map[e.target] for e in network.edges.values()]
    adjacency = csr_matrix((np.ones(len(s)), (s,t)), shape=(len(node_map),len(node_map)))
    weak_n, weak = connected_components(adjacency, directed=True, connection='weak')
    strong_n, strong = connected_components(adjacency, directed=True, connection='strong')
    topology = {'weak_components': int(weak_n), 'strong_components': int(strong_n),
                'largest_weak_fraction': float(np.bincount(weak).max()/len(weak)),
                'largest_strong_fraction': float(np.bincount(strong).max()/len(strong)),
                'self_loop_edges': sum(e.source == e.target for e in network.edges.values()),
                'policy': 'Report only; all valid components retained. No planar noding or snapping.'}
    edge_index = build_edge_index(network)
    strategy = RouteQueryStrategy('M4', None, network, 3000., graph, 'paper_ratio', 0.)
    validation = {'topology': topology, 'modes': {}, 'raw_source_line_values_verified': True}
    for kind, report in mode_reports.items():
        directory = root/'trajectories'/kind
        source_keys = set()
        observed_ids = set()
        total_points = 0
        smoke = []
        writer = ViewerBatchWriter(directory/'validation_viewer', network, title=f'Shenzhen {kind} validation')
        for batch in report['batches']:
            cfg = load_config(directory/batch['config'])
            data = pd.read_parquet(cfg['trajectories']['path'])
            keys = list(zip(data.raw_source_file, data.raw_source_line.astype(int)))
            source_keys.update(keys)
            if not data.sequence.dtype.kind in 'iu' or not data.id.dtype.kind in 'iu':
                raise AssertionError('Noninteger IDs or sequence')
            records = read_trajectories(cfg['trajectories']['path'], source_crs=METRIC_CRS,
                                        metric_crs=METRIC_CRS, graph_version=network.manifest.graph_version,
                                        dataset=cfg['dataset'], synthetic=False)
            if len(records) != batch['trajectories'] or len(data) != batch['points']:
                raise AssertionError('Batch count mismatch')
            for trajectory in records:
                if trajectory.trajectory_id in observed_ids or not 2 <= len(trajectory.xy) <= 500:
                    raise AssertionError('Repeated trajectory ID or viewer-incompatible point count')
                observed_ids.add(trajectory.trajectory_id)
                total_points += len(trajectory.xy)
                if len(smoke) < 20:
                    result = match_trajectory(trajectory.xy, trajectory.trajectory_id, network=network,
                                              index=edge_index, strategy=strategy, sigma=10., k=8, radius=50.)
                    writer.add(published_trajectory_sources(trajectory, root, published_root), result)
                    smoke.append({'trajectory_id': trajectory.trajectory_id, 'points': len(trajectory.xy),
                                  'matched': bool(result.matched), 'reason': result.reason})
            log(f'验证 {kind}/{batch["file"]}：{len(records)} 条轨迹')
        if len(source_keys) != report['retained_unique_records'] or total_points != report['written_points_including_shared_boundaries']:
            raise AssertionError('Retained provenance/count mismatch')
        excluded = pd.read_parquet(directory/'excluded.parquet')
        excluded_keys = set(zip(excluded.raw_source_file, excluded.raw_source_line.astype(int)))
        if source_keys & excluded_keys or len(source_keys)+len(excluded_keys) != report['raw_records']:
            raise AssertionError('Raw provenance partition failed')
        writer.finish()
        validation['modes'][kind] = {'validated_batches': len(report['batches']), 'validated_trajectories': len(observed_ids),
                                      'validated_points': total_points, 'raw_provenance_partition_passed': True,
                                      'smoke_selection': 'First 20 trajectory IDs; no filtering by outcome',
                                      'smoke': smoke, 'smoke_matched': sum(r['matched'] for r in smoke),
                                      'viewer_manifest': f'trajectories/{kind}/validation_viewer/viewer_manifest.json'}
    return validation


def verify_source_values(raw_root, dataset, mode_reports):
    """Re-read raw physical lines and compare every retained/excluded origin value."""
    for kind in mode_reports:
        directory = dataset/'trajectories'/kind
        tables = [pd.read_parquet(directory/b['file'], columns=['raw_source_file', 'raw_source_line',
                  'raw_vehicle_id','raw_time','raw_coordinate_1','raw_coordinate_2','raw_speed','raw_route'])
                  for b in mode_reports[kind]['batches']]
        tables.append(pd.read_parquet(directory/'excluded.parquet'))
        points = pd.concat(tables, ignore_index=True).drop_duplicates(['raw_source_file','raw_source_line'])
        for filename, group in points.groupby('raw_source_file', sort=False):
            group = group.sort_values('raw_source_line')
            p = raw_root/filename
            import csv
            with p.open(newline='', encoding='utf-8') as stream:
                reader = csv.reader(stream)
                if kind == 'taxi':
                    next(reader)
                rows = list(reader)
            expected_lines = np.arange(2 if kind == 'taxi' else 1, len(rows)+(2 if kind == 'taxi' else 1))
            if not np.array_equal(group.raw_source_line.to_numpy(), expected_lines):
                raise AssertionError(f'Incomplete source-line coverage: {filename}')
            raw = pd.DataFrame(rows)
            positions = {'raw_vehicle_id':0, 'raw_time':3 if kind == 'taxi' else 1,
                         'raw_coordinate_1':1 if kind == 'taxi' else 3,
                         'raw_coordinate_2':2 if kind == 'taxi' else 4,
                         ('raw_speed' if kind == 'taxi' else 'raw_route'):4 if kind == 'taxi' else 2}
            for column, position in positions.items():
                if not np.array_equal(group[column].astype(str).to_numpy(), raw[position].astype(str).to_numpy()):
                    raise AssertionError(f'Original value mismatch: {filename} {column}')
        log(f'{kind}：全部原始行号和原始字段逐值核对通过')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--raw-root', type=Path, default=ROOT.parent/'raw_data')
    parser.add_argument('--output', type=Path, default=ROOT/'shenzhen')
    args = parser.parse_args(argv)
    raw_root, output = args.raw_root.resolve(), args.output.resolve()
    if output.exists():
        raise FileExistsError(f'Refusing overwrite: {output}')
    if output == raw_root or raw_root in output.parents or output in raw_root.parents:
        raise ValueError('Raw and output trees must be separate')
    started = time.perf_counter()
    raw_before = inventory(raw_root)
    dirs_before = directory_inventory(raw_root)
    stage = output.with_name('.'+output.name+'-staging-'+uuid.uuid4().hex[:10])
    stage.mkdir()
    log(f'独立暂存目录：{stage}')
    boundary, edges, road_report = prepare_network(raw_root, stage/'road_network')
    network = read_network(stage/'road_network/edges.parquet', stage/'road_network/nodes.parquet', metric_crs=METRIC_CRS)
    road_report['graph_version'] = network.manifest.graph_version
    mode_reports, diagnostics = {}, {}
    next_id = next_segment = 1
    for kind in ('taxi', 'bus'):
        log(f'读取并诊断 {kind}')
        frame = read_raw(raw_root, kind)
        diagnostics[kind] = diagnose_coordinates(frame, kind, edges)
        log(f'{kind}：坐标对齐支持 WGS84，开始清洗和分批')
        report, next_id, next_segment = clean_mode(frame, kind, boundary, stage/'trajectories'/kind, next_id, next_segment)
        mode_reports[kind] = report
        del frame
    validation = validate_dataset(stage, network, mode_reports, output)
    verify_source_values(raw_root, stage, mode_reports)
    if inventory(raw_root) != raw_before or directory_inventory(raw_root) != dirs_before:
        raise AssertionError('Original files or directory tree changed')
    report = {'schema_version': 1, 'metric_crs': METRIC_CRS,
              'network': road_report, 'coordinate_diagnostics': diagnostics,
              'trajectories': mode_reports, 'validation': validation,
              'original_files_and_directories_unchanged': True,
              'temporal_limitation': '2026 OSM snapshot versus 2013 bus and 2014 taxi observations; road distance is not GPS accuracy.',
              'elapsed_seconds': round(time.perf_counter()-started, 3)}
    write_json(stage/'cleaning_report.json', report)
    with (stage/'README.md').open('x', encoding='utf-8') as stream:
        stream.write(readme(mode_reports, road_report))
    delivered_files = {p.relative_to(stage).as_posix(): {'bytes': p.stat().st_size, 'sha256': sha256(p)}
                       for p in sorted(stage.rglob('*')) if p.is_file()}
    manifest = {'schema_version': 1, 'dataset': 'shenzhen', 'raw_root': str(raw_root),
                'created_utc': datetime.now(timezone.utc).isoformat(), 'raw_files': raw_before,
                'raw_directories': dirs_before, 'files': delivered_files,
                'preparation_script': str(Path(__file__).resolve()), 'preparation_script_sha256': sha256(__file__),
                'metric_crs': METRIC_CRS, 'graph_version': network.manifest.graph_version,
                'synthetic': False}
    write_json(stage/'manifest.json', manifest)
    if output.exists():
        raise FileExistsError(f'Refusing overwrite: {output}')
    stage.rename(output)
    log(f'完成：{output}；耗时 {time.perf_counter()-started:.1f} 秒')


def readme(reports, network):
    summaries = '\n'.join(f'| {kind} | {r["raw_records"]:,} | {r["retained_unique_records"]:,} | {r["excluded_records"]:,} | {r["trajectories"]:,} | {len(r["batches"])} |'
                          for kind,r in reports.items())
    return f'''# 深圳 FastMM 输入数据

原始文件只读保留；处理规则及逐项计数见 `cleaning_report.json`，所有原始和交付文件的 SHA-256 见 `manifest.json`。

| 数据 | 原始记录 | 保留的唯一观测 | 隔离记录 | 输出轨迹 | 批次 |
|---|---:|---:|---:|---:|---:|
{summaries}

## 文件与使用

`road_network/edges.parquet` 和 `nodes.parquet` 是 EPSG:32650 GeoParquet，包含 {network['directed_edges']:,} 条已展开有向边、{network['nodes']:,} 个节点。`boundary.geojson` 为 WGS84 深圳行政边界。

`trajectories/taxi/` 和 `trajectories/bus/` 中每个 `part-*.parquet` 都有对应 `part-*.json` 项目配置。`index.parquet` 记录轨迹与批次、原始车辆、日期、线路和切分原因。`excluded.parquet` 不是匹配输入，保留被隔离记录的原始字段、来源及唯一主要原因。

在项目根目录运行（结果路径必须尚不存在）：

```bash
.venv/bin/python scripts/run_pipeline.py --config shenzhen/trajectories/taxi/part-00001.json
.venv/bin/python scripts/run_pipeline.py --config shenzhen/trajectories/bus/part-00001.json
.venv/bin/python road_viewer/server.py --config shenzhen/trajectories/taxi/part-00001.json --results shenzhen/trajectories/taxi/validation_viewer --no-browser
```

配置路径相对于配置文件；默认 M4、r=50m、sigma=10m、k=8，不依赖 UBODT。输出指向项目 `results/`。每批至多 100,000 个点和 1,000 条轨迹，可逐批调用标准入口。全量输入均已用项目实际读取器验证；每类前 20 条轨迹已匹配并导出至 `validation_viewer/`。这些抽样结果不代表准确率。

## 坐标、时间与来源

两类原始经纬度均以 WGS84 解释，依据移动观测分别比较 WGS84、GCJ-02、BD-09 假设后的道路对齐结果；这是诊断推定，未经原始元数据确认，未执行纠偏。所有匹配输入已投影至 EPSG:32650。原始出租车 `lat` 实际为经度、`lon` 实际为纬度。

出租车保留源文件中的 2014 年 UTC（Z）时间；公交保留所有 2013 年有效记录，以 Asia/Shanghai 解析并按北京时间日期分段。输出 timestamp 为带 Z 的 UTC ISO 时间。公交线路前导零保留。未按 PDF 中的 2013 年采集时窗截取，也未改写出租车年份。

每个输入点附加 `raw_source_file`（相对于 manifest.raw_root）、`raw_source_line`（1 起算的物理行号）、原始车辆和时间、`raw_coordinate_1/2`、速度或线路。出租车 coordinate_1/2 对应原 lat/lon 列，公交对应第 4/5 列；其原始文本完整保存。标准读取器的 SourceObservation 指向清洗 Parquet 及记录索引，再由这些附加列追溯原始 GPS。所有观测均为 synthetic=false，没有吸附、插值、平滑或重采样。

## 清洗和切分

无效时间、公交非 2013 年记录、无效坐标及深圳边界外观测被隔离。同车同时间同位置保留原始文件顺序中的第一个代表，其余记为 duplicate_observation；同车同时间不同位置的非重复代表全部隔离。重复记录不触发断开，其他可定位时间的隔离记录触发连续性屏障。

按车辆、日期、公交线路变化、时间间隔超过 300 秒、相邻观测推算速度超过 150 km/h 分段；不足两点的段隔离。长段以最多 500 点切分，相邻片段共享一个边界点，所以写出点数略多于保留的唯一原始观测数。静止记录正常保留。轨迹和 parent_segment_id 全局唯一且稳定。

路网使用真实 OSM 节点引用切分，以有向边 source→target 的顺序保存几何；双向补反向边，反向单行反转几何。保留平行边、小连通分量及公交专用道路，保留原始通行标签；当前匹配器不执行车辆类别、条件通行或转向限制。二维交叉不自动建立连接。高速及高速连接道、roundabout/circular 默认单向，显式 oneway=no 优先；条件或无法解释的方向隔离。

## 适用限制与复现

OSM 快照时间为 {network['snapshot_utc']}，公交 GPS 来自 2013 年、出租车来自 2014 年。历史道路变化可能影响匹配；没有按“离当前路网远”删除观测。完成率、候选距离和投影偏移均不是定位或匹配准确率。

原 GPS 的随附 SampleData.pdf 标注学术研究用途，并要求引用：Desheng Zhang et al. Exploring Human Mobility with Multi-Source Data at Extremely Large Metropolitan Scales. MobiCom 2014。该 PDF 描述的出租车样例与实际 guang.csv 的年份及字段不同，实际文件内容优先。

清洗依赖项目 Python 环境，另需 osmium>=4.3。复现必须选择新的输出目录：

```bash
.venv/bin/python scripts/prepare_shenzhen.py --raw-root /home/ubuntu/raw_data --output /tmp/shenzhen_reproduced
```

脚本先在独立暂存目录生成数据；完成全量读取、来源核对、原始哈希复核后再发布目标目录，拒绝覆盖已有目录。中断产生的暂存目录不是交付数据。
'''


if __name__ == '__main__':
    main()
