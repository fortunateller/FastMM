"""Read mapped vector or WKT tables, then use the existing strict network parser."""
from pathlib import Path
from dataclasses import replace

import geopandas as gpd
import pandas as pd
from pyproj import CRS
import shapely

from ..crs import metric_crs as require_metric_crs
from ..network.parser import _from_gdf, _file_hashes


def map_fields(frame, fields=None):
    """Mappings are canonical name -> input name; reject ambiguous collisions."""
    fields = fields or {}
    if not isinstance(fields, dict) or any(not isinstance(v, str) for v in fields.values()):
        raise ValueError('fields must map standard names to source column names')
    if len(set(fields.values())) != len(fields):
        raise ValueError('A source column cannot supply multiple fields')
    for canonical, original in fields.items():
        if original not in frame:
            raise ValueError(f'Missing input column: {original}')
        if canonical != original and canonical in frame:
            raise ValueError(f'Ambiguous input column: {canonical}')
    return frame.rename(columns={original: canonical for canonical, original in fields.items()})


def read_frame(path, *, source_crs=None, fields=None, geometry=True):
    path = Path(path)
    if path.suffix.lower() == '.csv':
        frame = pd.read_csv(path, sep=None, engine='python', encoding='utf-8-sig')
    elif path.suffix.lower() == '.parquet':
        try:
            frame = gpd.read_parquet(path) if geometry else pd.read_parquet(path)
        except ValueError:
            frame = pd.read_parquet(path)
    else:
        frame = gpd.read_file(path, ignore_geometry=not geometry)
    # Preserve the active geometry when its input name is explicitly mapped.
    active = frame.geometry.name if isinstance(frame, gpd.GeoDataFrame) else None
    frame = map_fields(frame, fields)
    if active and fields and fields.get('geometry') == active:
        frame = frame.set_geometry('geometry')
    if not geometry:
        return frame
    embedded = getattr(frame, 'crs', None)
    if embedded is not None and source_crs is not None and CRS(embedded) != CRS(source_crs):
        raise ValueError('source_crs differs from the file CRS')
    crs = embedded or source_crs
    if crs is None:
        raise ValueError('An embedded CRS or explicit source_crs is required')
    if 'geometry' not in frame:
        if {'x', 'y'} <= set(frame):
            shapes = gpd.points_from_xy(frame.x, frame.y)
        else:
            raise ValueError('geometry or x/y columns are required')
    else:
        shapes = frame['geometry']
        if len(shapes) and isinstance(shapes.iloc[0], str):
            shapes = shapely.from_wkt(shapes.to_numpy())
    return gpd.GeoDataFrame(frame, geometry=shapes, crs=crs)


def read_network(edges, nodes=None, *, metric_crs=None, source_crs=None,
                 fields=None, node_fields=None, attributes=None):
    """Optional explicit reprojection occurs here, never inside the core parser."""
    paths = [Path(p) for p in (edges, nodes, attributes) if p]
    before = _file_hashes(paths)
    edge_frame = read_frame(edges, source_crs=source_crs, fields=fields)
    if edge_frame.empty: raise ValueError('Road network cannot be empty')
    input_crs = edge_frame.crs.to_string()
    target = require_metric_crs(metric_crs or edge_frame.crs)
    edge_frame = edge_frame.to_crs(target)
    node_frame = None
    if nodes:
        node_frame = read_frame(nodes, source_crs=source_crs, fields=node_fields).to_crs(target)
        # x/y are derived from the transformed Point geometry.
        if 'x' in node_frame: node_frame['x'] = node_frame.geometry.x
        if 'y' in node_frame: node_frame['y'] = node_frame.geometry.y
    attrs = read_frame(attributes, fields={k:v for k,v in (fields or {}).items() if k!='geometry'}, geometry=False) if attributes else None
    result = _from_gdf(edge_frame, node_frame, expected_crs=target.to_string(),
                       validate_schema=True, attributes_gdf=attrs, file_hashes=before)
    if before != _file_hashes(paths):
        raise ValueError('Input network changed during reading')
    return replace(result, diagnostics={**result.diagnostics, 'input_crs': input_crs})
