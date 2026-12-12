"""R-tree indexes bound to immutable directed geometry and original edge order.

Memory indexes are rebuilt from checksummed MBR NPY caches, never pickled.
Disk indexes additionally persist libspatialindex .dat/.idx files. A mismatch
raises GraphVersionError; rebuild explicitly at a NEW path, preserving evidence.
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import time

import numpy as np
from pyproj import CRS
from rtree import index as rindex
import shapely

from ..errors import GraphVersionError


def _sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _signature(network):
    crs = CRS.from_epsg(network.srid)
    if not crs.is_projected or not all(a.unit_conversion_factor == 1 for a in crs.axis_info):
        raise ValueError("index requires projected metre coordinates")
    ids = np.asarray(tuple(network.edges), dtype=np.int64)
    h = hashlib.sha256(ids.astype('<i8').tobytes())
    # Recompute actual geometries even when a caller supplies a stale manifest.
    geometry = np.asarray([e.geometry for e in network.edges.values()], dtype=object)
    for wkb in shapely.to_wkb(geometry, byte_order=1, output_dimension=2):
        h.update(wkb)
    return {"srid": network.srid, "n_edges": len(ids), "geometry_order": h.hexdigest(),
            "graph_version": network.manifest.graph_version if network.manifest else None}, ids, geometry


def _sources(network):
    if network is None or network.manifest is None:
        return {}
    result = {}
    for name in network.manifest.graph_files_sha256:
        path = Path(name)
        if path.is_file():
            stat = path.stat()
            result[str(path)] = [stat.st_size, stat.st_mtime_ns]
    return result


def _properties(leaf_capacity):
    p = rindex.Property()
    if leaf_capacity is not None:
        if isinstance(leaf_capacity, bool) or int(leaf_capacity) != leaf_capacity or leaf_capacity < 4:
            raise ValueError("leaf_capacity must be an integer >=4")
        p.leaf_capacity = int(leaf_capacity)
        p.near_minimum_overlap_factor = min(32, int(leaf_capacity)-1)
    return p


def _open_disk_copy(folder, properties):
    # libspatialindex may rewrite metadata on close even for a query-only
    # handle. Published cache files must stay byte-identical. Each reader owns
    # a temporary disk copy; load timing includes the copy and index opening.
    temporary = tempfile.TemporaryDirectory(prefix='rtree-reader-', dir=folder.parent)
    try:
        target = Path(temporary.name)/'tree'
        shutil.copyfile(folder/'tree.dat', target.with_suffix('.dat'))
        shutil.copyfile(folder/'tree.idx', target.with_suffix('.idx'))
        return rindex.Index(str(target), properties=properties), temporary
    except BaseException:
        temporary.cleanup()
        raise


@dataclass
class EdgeIndex:
    index: object
    eid_to_idx: dict
    idx_to_eid: np.ndarray
    bounds: tuple
    n_edges: int
    build_time_s: float
    mbrs: np.ndarray
    signature: dict
    geometry: np.ndarray | None = None
    network: object = None
    mode: str = 'memory'
    closed: bool = False
    temporary: object = None

    def validate(self, network):
        if self.closed:
            raise ValueError("index is closed")
        if self.network is network:
            return
        signature, ids, geometry = _signature(network)
        if signature != self.signature or not np.array_equal(ids, self.idx_to_eid):
            raise GraphVersionError("index graph/geometry/order mismatch; rebuild at a new path")
        self.geometry, self.network = geometry, network

    def close(self):
        if not self.closed:
            self.index.close()
            self.closed = True
            if self.temporary is not None:
                self.temporary.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def build_edge_index(network, *, mode='memory', path=None, leaf_capacity=None):
    if mode not in {'memory', 'disk'} or (mode == 'disk' and path is None):
        raise ValueError("mode must be memory/disk; disk requires path")
    t = time.perf_counter()
    signature, ids, geometry = _signature(network)
    mbrs = shapely.bounds(geometry).reshape(-1, 4)
    if not np.isfinite(mbrs).all() or np.any(shapely.get_type_id(geometry) != 1):
        raise ValueError("edges require finite nonempty LineStrings")
    p = _properties(leaf_capacity)
    folder = Path(path) if path is not None else None
    temporary = None
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=False)
    base = str(folder/'tree') if mode == 'disk' else None
    idx = rindex.Index(base, properties=p) if base else rindex.Index(properties=p)
    # Deliberately measure insertion construction, as required by W9-T1.
    for i, bounds in enumerate(mbrs):
        idx.insert(i, tuple(bounds))
    bounds = tuple(idx.bounds) if len(ids) else (np.nan,)*4
    elapsed = time.perf_counter()-t
    if folder is not None:
        np.save(folder/'idx_to_eid.npy', ids, allow_pickle=False)
        np.save(folder/'mbrs.npy', mbrs, allow_pickle=False)
        if mode == 'disk':
            idx.close()
        files = {f.name: _sha(f) for f in folder.iterdir() if f.is_file()}
        meta = dict(schema='edge-index-v1', mode=mode, signature=signature,
                    source_stats=_sources(network), leaf_capacity=leaf_capacity,
                    files=files, build_time_s=elapsed)
        (folder/'manifest.json').write_text(json.dumps(meta, indent=2), encoding='utf-8')
        if mode == 'disk':
            idx, temporary = _open_disk_copy(folder, p)
    ids.flags.writeable = False
    mbrs.flags.writeable = False
    return EdgeIndex(idx, {int(e): i for i, e in enumerate(ids)}, ids, bounds,
                     len(ids), elapsed, mbrs, signature, geometry, network, mode, temporary=temporary)


def load_edge_index(path, network=None):
    folder = Path(path)
    meta = json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
    if meta['schema'] != 'edge-index-v1' or meta['mode'] not in {'memory', 'disk'}:
        raise GraphVersionError("unknown index cache schema/mode")
    expected_files = {'idx_to_eid.npy', 'mbrs.npy'} | ({'tree.dat', 'tree.idx'} if meta['mode'] == 'disk' else set())
    if set(meta['files']) != expected_files:
        raise GraphVersionError("invalid cache file inventory")
    for name, expected in meta['files'].items():
        if _sha(folder/name) != expected:
            raise GraphVersionError("index cache checksum mismatch")
    for name, expected in meta['source_stats'].items():
        source = Path(name)
        if not source.is_file() or [source.stat().st_size, source.stat().st_mtime_ns] != expected:
            raise GraphVersionError("source fingerprint changed; rebuild at a new path")
    ids = np.load(folder/'idx_to_eid.npy', allow_pickle=False)
    mbrs = np.load(folder/'mbrs.npy', allow_pickle=False)
    if ids.dtype != np.int64 or mbrs.shape != (len(ids), 4) or len(ids) != meta['signature']['n_edges']:
        raise GraphVersionError("invalid index array shape/type")
    t = time.perf_counter()
    p = _properties(meta['leaf_capacity'])
    temporary = None
    if meta['mode'] == 'disk':
        idx, temporary = _open_disk_copy(folder, p)
    else:
        idx = rindex.Index(properties=p)
        for i, bounds in enumerate(mbrs):
            idx.insert(i, tuple(bounds))
    if len(idx) != len(ids):
        idx.close()
        raise GraphVersionError("index entry count mismatch")
    ids.flags.writeable = False
    mbrs.flags.writeable = False
    obj = EdgeIndex(idx, {int(e): i for i, e in enumerate(ids)}, ids,
                    tuple(idx.bounds) if len(ids) else (np.nan,)*4,
                    len(ids), time.perf_counter()-t, mbrs, meta['signature'], mode=meta['mode'], temporary=temporary)
    try:
        if network is not None:
            obj.validate(network)
    except BaseException:
        obj.close()
        raise
    return obj
