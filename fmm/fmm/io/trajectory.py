"""Canonical point tables and LineStrings -> immutable metric trajectories."""
import csv
import datetime as dt
from decimal import Decimal, InvalidOperation
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from pyproj import CRS, Transformer
import shapely

from ..crs import metric_crs as require_metric_crs
from ..trajectory import SourceObservation, Trajectory
from .network import map_fields


def _utc(value):
    """Explicit UTC ISO text or Unix seconds, represented exactly in microseconds."""
    text = str(value)
    try:
        number = Decimal(text)
    except InvalidOperation:
        stamp = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError('ISO timestamps must include a timezone')
        epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
        delta = stamp.astimezone(dt.timezone.utc)-epoch
        result = (delta.days*86400+delta.seconds)*1_000_000+delta.microseconds
    else:
        if not number.is_finite() or number*1_000_000 != (number*1_000_000).to_integral_value():
            raise ValueError('Timestamp must be finite with at most microsecond precision')
        result = int(number*1_000_000)
    if not -(2**63) <= result < 2**63:
        raise ValueError('Timestamp exceeds int64 microseconds')
    return result


def _series(value, count):
    values = value.split(',') if isinstance(value, str) else list(value)
    if len(values) != count:
        raise ValueError('Per-point time values must align with geometry coordinates')
    return values


def read_trajectories(path, *, source_crs, metric_crs, graph_version,
                      fields=None, sample_interval_s=None, dataset='', synthetic=False, limit=None):
    """Preserve point order unless an explicit sequence column is supplied.

    This standard reader intentionally does not interpret city-specific arrays
    or infer vehicle/time semantics. Custom adapters can construct Trajectory.
    """
    path = Path(path).resolve()
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError('limit must be a positive integer')
    target = require_metric_crs(metric_crs)
    source = CRS.from_user_input(source_crs) if source_crs else None
    csv_lines = None
    if path.suffix.lower() == '.csv':
        with path.open(encoding='utf-8-sig', newline='') as stream:
            sample = stream.read(8192)
            stream.seek(0)
            if not sample.strip(): raise ValueError('Trajectory CSV is empty')
            reader = csv.reader(stream, delimiter=';' if ';' in sample.splitlines()[0] else ',')
            next(reader)
            csv_lines = []
            while True:
                line = reader.line_num+1
                try: row = next(reader)
                except StopIteration: break
                if row: csv_lines.append(line)
        frame = pd.read_csv(path, sep=';' if ';' in sample.splitlines()[0] else ',', encoding='utf-8-sig')
    elif path.suffix.lower() == '.parquet':
        try: frame = gpd.read_parquet(path)
        except ValueError: frame = pd.read_parquet(path)
    else:
        frame = gpd.read_file(path)
    embedded = getattr(frame, 'crs', None)
    if embedded is not None:
        if source is not None and CRS(embedded) != source:
            raise ValueError('Trajectory source_crs differs from the file CRS')
        source = CRS(embedded)
    if source is None:
        raise ValueError('Trajectory source_crs is required when the file has no CRS')
    frame = map_fields(frame, fields)
    identifier = 'id' if 'id' in frame else 'trajectory_id'
    if identifier not in frame or not pd.api.types.is_integer_dtype(frame[identifier]) or pd.api.types.is_bool_dtype(frame[identifier]):
        raise ValueError('Exact integer id or trajectory_id column required')
    if frame[identifier].isna().any():
        raise ValueError('Trajectory IDs cannot be null')
    if csv_lines is not None and len(csv_lines) != len(frame):
        raise ValueError('CSV records could not be aligned with physical source lines')
    geometry_col = 'geometry' if 'geometry' in frame else 'geom' if 'geom' in frame else None
    if geometry_col:
        shapes = frame[geometry_col].to_numpy()
        if len(shapes) and isinstance(shapes[0], str): shapes = shapely.from_wkt(shapes)
        frame = frame.copy()
        frame['_shape'] = shapes
        kinds = {g.geom_type for g in shapes if g is not None}
        if not kinds <= {'Point', 'LineString'} or len(kinds) > 1 or any(g is None or g.is_empty or g.has_z or shapely.has_m(g) for g in shapes):
            raise ValueError('Use nonempty 2D Point or LineString geometry consistently')
        is_line = kinds == {'LineString'}
    else:
        is_line = False
    if is_line and frame[identifier].duplicated().any():
        raise ValueError('LineString records require unique trajectory IDs')
    if sample_interval_s is not None:
        if isinstance(sample_interval_s, bool) or not np.isfinite(sample_interval_s) or sample_interval_s <= 0:
            raise ValueError('sample_interval_s must be positive and finite')
    transform = Transformer.from_crs(source, target, always_xy=True)
    records = []
    for tid, group in frame.groupby(identifier, sort=False):
        if limit is not None and len(records) >= limit: break
        if not is_line and 'sequence' in group:
            if (not pd.api.types.is_integer_dtype(group.sequence) or group.sequence.isna().any() or
                    group.sequence.duplicated().any()):
                raise ValueError('sequence must contain unique integers within each trajectory')
            group = group.sort_values('sequence', kind='stable')
        indices = group.index.tolist()
        if is_line:
            points = np.asarray(group['_shape'].iloc[0].coords, dtype=float)
            row_index = indices[0]
            sources = tuple(SourceObservation(str(path), csv_lines[row_index] if csv_lines else None,
                                              row_index, i) for i in range(len(points)))
        else:
            if {'x', 'y'} <= set(group): points = group[['x', 'y']].to_numpy(dtype=float)
            elif geometry_col: points = np.array([[g.x, g.y] for g in group['_shape']])
            else: raise ValueError('Point tables require x/y or Point geometry')
            sources = tuple(SourceObservation(str(path), csv_lines[i] if csv_lines else None, i, j)
                            for j, i in enumerate(indices))
        points = np.column_stack(transform.transform(points[:, 0], points[:, 1]))
        n = len(points)
        utc, elapsed = None, None
        if 'timestamp' in group:
            values = _series(group.timestamp.iloc[0], n) if is_line else group.timestamp.tolist()
            utc = np.array([_utc(v) for v in values], dtype=np.int64)
        if 'elapsed_s' in group:
            values = _series(group.elapsed_s.iloc[0], n) if is_line else group.elapsed_s.tolist()
            elapsed = np.asarray(values, dtype=float)
        elif utc is not None:
            elapsed = np.array([(int(v)-int(utc[0]))/1e6 for v in utc])
        elif sample_interval_s is not None:
            elapsed = np.arange(n)*sample_interval_s
        vehicle = ''
        if 'vehicle_id' in group:
            if group.vehicle_id.isna().any() or group.vehicle_id.astype(str).nunique() != 1:
                raise ValueError('vehicle_id must be consistent within a trajectory')
            vehicle = str(group.vehicle_id.iloc[0])
        records.append(Trajectory(int(tid), vehicle, points, utc, sources, target.to_string(),
                                  graph_version, dataset=dataset, synthetic=synthetic, elapsed_s=elapsed))
    return records
