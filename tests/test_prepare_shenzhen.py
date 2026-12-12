"""Transformation/lineage tests for the supplied Shenzhen dataset adapter."""
import importlib.util
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest
from shapely.geometry import box

SPEC = importlib.util.spec_from_file_location('prepare_shenzhen', Path(__file__).resolve().parents[1]/'scripts/prepare_shenzhen.py')
prep = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = prep
SPEC.loader.exec_module(prep)


def test_direction_precedence_and_conditional_rejection():
    assert prep.road_directions({'oneway':'-1'}) == (-1,)
    assert prep.road_directions({'oneway':'no','junction':'roundabout'}) == (1,-1)
    assert prep.road_directions({'junction':'roundabout'}) == (1,)
    assert prep.road_directions({'highway':'motorway_link'}) == (1,)
    assert prep.road_directions({'highway':'residential'}) == (1,-1)
    with pytest.raises(ValueError):
        prep.road_directions({'oneway':'reversible'})
    with pytest.raises(ValueError):
        prep.road_directions({'oneway':'yes', 'oneway:conditional':'no @ (18:00-20:00)'})


def test_shared_osm_nodes_parallel_edges_and_grade_separation():
    tags = {'highway':'residential'}
    ways = [
        prep.RawWay(1, (1,2,3), ((114.,22.5),(114.001,22.5),(114.002,22.5)), tags),
        prep.RawWay(2, (2,4), ((114.001,22.5),(114.001,22.501)), tags),
        # Same coordinates at a different OSM node: a grade-separated crossing.
        prep.RawWay(3, (5,6,7), ((114.0005,22.499),(114.0005,22.5),(114.0005,22.501)), tags),
        prep.RawWay(4, (2,4), ((114.001,22.5),(114.0012,22.5005),(114.001,22.501)), tags),
        prep.RawWay(5, (8,9), ((114.003,22.5),(114.004,22.5)), {**tags,'oneway':'-1'}),
    ]
    rows, rejects = prep.expand_ways(ways, box(113,22,115,23))
    assert not rejects
    assert len(rows) == 11
    assert len({r['id'] for r in rows}) == len(rows)
    assert len([r for r in rows if r['osmid'] == 1]) == 4
    assert len([r for r in rows if r['osmid'] == 3]) == 2
    assert len([r for r in rows if r['source'] == 2 and r['target'] == 4]) == 2
    reverse = [r for r in rows if r['osmid'] == 5][0]
    assert (reverse['source'], reverse['target']) == (9,8)
    assert reverse['geometry'].coords[0] == (114.004,22.5)


@pytest.mark.parametrize('size', [2,499,500,501,999,1000,1498])
def test_chunks_preserve_all_points_and_link_boundaries(size):
    chunks = list(prep.chunk_ranges(size))
    assert all(2 <= b-a <= 500 for a,b in chunks)
    assert set(i for a,b in chunks for i in range(a,b)) == set(range(size))
    assert all(left[1]-1 == right[0] for left,right in zip(chunks,chunks[1:]))


def test_taxi_lat_lon_and_explicit_utc(tmp_path):
    (tmp_path/'guang.csv').write_text('id,lat,lon,time,speed\n0,114.01,22.51,2014-10-22T02:54:30.000Z,42\n')
    raw = prep.read_raw(tmp_path, 'taxi')
    assert raw.longitude.iloc[0] == 114.01
    assert raw.latitude.iloc[0] == 22.51
    assert raw.raw_source_line.iloc[0] == 2
    stamps, dates, valid_year = prep.timestamp_columns(raw, 'taxi')
    assert str(stamps.iloc[0]) == '2014-10-22 02:54:30+00:00'
    raw.loc[0, 'raw_time'] = '2014-10-22T02:54:30'
    assert prep.timestamp_columns(raw, 'taxi')[0].isna().all()


def test_bus_cross_file_cleanup_dates_conflicts_and_lineage(tmp_path):
    raw_root = tmp_path/'raw'
    bus_dir = raw_root/'Bus GPS'
    bus_dir.mkdir(parents=True)
    (bus_dir/'06-08').write_text(
        '01,2013-10-21 07:00:20,00380,114.0001,22.5\n'
        '01,2013-10-21 07:00:00,00380,114,22.5\n'
        '01,2013-10-22 07:00:00,00380,114,22.5\n'
        '01,2013-10-22 07:00:20,00380,114.0001,22.5\n'
        '01,2013-10-22 07:00:40,00380,114.0002,22.5\n'
        '01,0001-06-07 07:00:00,00380,114,22.5\n'
        '01,2013-10-22 08:00:00,00380,0,0\n'
    )
    (bus_dir/'08-10').write_text(
        '01,2013-10-22 07:00:00,00380,114,22.5\n'
        '01,2013-10-22 07:00:40,00380,114.002,22.5\n'
        '01,2013-10-22 07:01:00,00380,114.0003,22.5\n'
        '01,2013-10-22 07:01:20,00380,114.0004,22.5\n'
        '01,2013-10-22 07:30:00,00380,114.0004,22.5\n'
    )
    raw = prep.read_raw(raw_root, 'bus')
    destination = tmp_path/'trajectories'/'bus'
    report, next_id, next_parent = prep.clean_mode(raw, 'bus', box(113,22,115,23), destination)
    assert report['raw_records'] == 12
    assert report['retained_unique_records'] == 6
    assert report['trajectories'] == 3
    assert report['retained_dates'] == ['2013-10-21','2013-10-22']
    assert report['excluded_reasons'] == {'outside_2013_bus_year':1,'invalid_coordinate':1,
        'duplicate_observation':1,'conflicting_position_at_same_time':2,'singleton_after_segmentation':1}
    data = pd.read_parquet(destination/'part-00001.parquet')
    assert data.raw_route.unique().tolist() == ['00380']
    assert data.timestamp.iloc[0] == '2013-10-20T23:00:00.000000Z'
    assert data.groupby('id').size().tolist() == [2,2,2]
    assert data.groupby('id').sequence.apply(list).tolist() == [[0,1]]*3
    prep.verify_source_values(raw_root, tmp_path, {'bus': report})


def test_speed_and_gap_split_without_invented_points(tmp_path):
    raw_root = tmp_path/'raw'
    raw_root.mkdir()
    (raw_root/'guang.csv').write_text(
        'id,lat,lon,time,speed\n'
        '0,114,22.5,2014-10-22T00:00:00Z,0\n'
        '0,114.0001,22.5,2014-10-22T00:00:20Z,0\n'
        '0,114.1,22.5,2014-10-22T00:00:21Z,0\n'
        '0,114.1001,22.5,2014-10-22T00:00:41Z,0\n'
        '0,114.1002,22.5,2014-10-22T00:20:00Z,0\n'
        '0,114.1003,22.5,2014-10-22T00:20:20Z,0\n'
    )
    report, _, _ = prep.clean_mode(prep.read_raw(raw_root,'taxi'), 'taxi', box(113,22,115,23), tmp_path/'output')
    assert report['trajectories'] == 3
    assert report['retained_unique_records'] == 6
    assert report['excluded_records'] == 0
    index = pd.read_parquet(tmp_path/'output/index.parquet')
    assert 'speed_gt_150kmh' in index.split_reason.iloc[1]
    assert 'gap_gt_300s' in index.split_reason.iloc[2]


def test_gcj_roundtrip_for_diagnostic():
    lon, lat = np.array([113.9,114.1,114.5]), np.array([22.5,22.6,22.7])
    actual = prep.gcj_inverse(*prep.gcj_forward(lon,lat))
    np.testing.assert_allclose(actual, (lon,lat), rtol=0, atol=1e-9)


def test_viewer_provenance_survives_atomic_publication(tmp_path):
    from fmm.trajectory import Trajectory, SourceObservation
    stage, published = tmp_path/'.staging', tmp_path/'shenzhen'
    source = stage/'trajectories/taxi/part-00001.parquet'
    trajectory = Trajectory(1, 'taxi:0', np.array([[500000.,2500000.],[500001.,2500001.]]),
        None, (SourceObservation(str(source), record_index=0), SourceObservation(str(source), record_index=1)),
        prep.METRIC_CRS, '0'*64)
    moved = prep.published_trajectory_sources(trajectory, stage, published)
    assert all(s.source_file == str(published/'trajectories/taxi/part-00001.parquet') for s in moved.sources)
    assert [s.record_index for s in moved.sources] == [0,1]
    np.testing.assert_array_equal(moved.xy, trajectory.xy)
