"""Versioned JSON configuration. Relative paths belong to the config directory."""
import json
import math
from pathlib import Path

from ..crs import metric_crs


def load_config(path):
    path = Path(path).resolve()
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] != 1:
        raise ValueError('Expected dataset configuration schema_version=1')
    allowed = {'schema_version', 'dataset', 'metric_crs', 'network', 'trajectories', 'matching', 'output', 'viewer'}
    if set(data)-allowed:
        raise ValueError(f'Unknown config fields: {sorted(set(data)-allowed)}')
    if 'metric_crs' not in data:
        raise ValueError('metric_crs is required')
    metric_crs(data['metric_crs'])
    sections = {
        'network': {'edges', 'nodes', 'attributes', 'source_crs', 'fields', 'node_fields'},
        'trajectories': {'path', 'source_crs', 'fields', 'sample_interval_s', 'synthetic'},
        'matching': {'mode', 'k', 'r', 'sigma', 'delta', 'reverse_tolerance', 'model_profile', 'score_mode', 'ubodt', 'csr', 'index', 'limit', 'seed'},
        'output': {'path', 'format', 'metrics', 'viewer'},
        'viewer': {'title', 'places', 'attribution'},
    }
    for name, keys in sections.items():
        value = data.setdefault(name, {})
        if not isinstance(value, dict) or set(value)-keys:
            raise ValueError(f'Invalid {name} configuration fields')
    for section, keys in [('network', ('edges', 'nodes', 'attributes')),
                          ('trajectories', ('path',)), ('matching', ('ubodt', 'csr', 'index')),
                          ('output', ('path', 'metrics', 'viewer'))]:
        for key in keys:
            value = data[section].get(key)
            if value:
                if not isinstance(value, str):
                    raise ValueError(f'{section}.{key} must be a path string')
                data[section][key] = str((path.parent / value).resolve())
    if not data['network'].get('edges'):
        raise ValueError('network.edges is required')
    if type(data['trajectories'].get('synthetic', False)) is not bool:
        raise ValueError('trajectories.synthetic must be boolean')
    viewer = data['viewer']
    for key in ('title', 'attribution'):
        if key in viewer and not isinstance(viewer[key], str):
            raise ValueError(f'viewer.{key} must be text')
    places = viewer.get('places', [])
    if not isinstance(places, list):
        raise ValueError('viewer.places must be a list')
    for place in places:
        if (not isinstance(place, dict) or set(place)!={'name','longitude','latitude'} or
                not isinstance(place['name'], str) or
                any(type(place[k]) not in (int,float) or not math.isfinite(place[k]) for k in ('longitude','latitude')) or
                not -180<=place['longitude']<=180 or not -85<=place['latitude']<=85):
            raise ValueError('Each place needs name, longitude and latitude in WGS84')
    if not isinstance(data.get('dataset',''), str):
        raise ValueError('dataset must be text')
    return data
