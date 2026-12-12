"""Bounded, version-bound UBODT columns. All stored indices are CSR rows/slots."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass, field
import hashlib
import json
from numbers import Integral
from pathlib import Path
import struct
import time
from types import MappingProxyType
from typing import Iterator, Sequence

import numpy as np

from ..errors import GraphVersionError, IntegrityError
from ..network.graph_builder import CSRGraph, Graph
from .dijkstra import _delta, dijkstra_all_sources

SCHEMA = 'bishe-ubodt-columns-1'
DTYPES = dict(target='<u4', next_n='<u4', prev_n='<u4', next_e='<u4', distance='<f8')
TIE_RULE = 'heap(distance,csr_node);stable_csr_edges;strict_improvement;first_equal_kept'
DISTANCE_TOL_M = 1e-6
SUFFIX_TOL_M = 1e-7


class ResourceBudgetError(IntegrityError):
    """The declared buffer/cache budget cannot service this request."""


@dataclass(frozen=True, slots=True)
class UBRecord:
    source: int
    target: int
    next_n: int
    prev_n: int
    next_e: int
    distance_m: float

    @property
    def n_o(self): return self.source
    @property
    def n_d(self): return self.target
    @property
    def dist(self): return self.distance_m


UBODTRecord = UBRecord


@dataclass(slots=True)
class UBBlock:
    """One source's ascending-target, bounded vector block (writer fast path)."""
    source: int
    target: np.ndarray
    next_n: np.ndarray
    prev_n: np.ndarray
    next_e: np.ndarray
    distance: np.ndarray

    def __len__(self): return len(self.target)


@dataclass(slots=True)
class UBManifest:
    schema_version: str
    graph_version: str
    csr_version: str
    graph_files_sha256: dict
    node_mapping_sha256: str
    edge_mapping_sha256: str
    geometry_order_sha256: str
    weights_sha256: str
    hash_algorithm: str
    crs: str
    units: str
    delta_m: float
    scope: str
    source_coverage: str
    n_nodes: int
    n_edges: int
    record_count: int = 0
    dtype_endian: str = 'little'
    files: list = field(default_factory=list)
    generator_version: str = 'bishe-w8-1'
    validation_status: str = 'incomplete'
    tie_rule: str = TIE_RULE
    distance_tol_m: float = DISTANCE_TOL_M
    suffix_tol_m: float = SUFFIX_TOL_M
    origin: dict = field(default_factory=dict)
    sources: list | None = None
    od_coverage: list | None = None
    suffix_validation: str = 'pending'


def array_sha(a):
    return hashlib.sha256(np.ascontiguousarray(a).tobytes()).hexdigest()


def file_sha(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def manifest_for(graph: CSRGraph, delta_m: float, *, sources=None, origin=None,
                 od_coverage=None) -> UBManifest:
    if not isinstance(graph, CSRGraph): raise TypeError('only validated CSRGraph is supported')
    if graph.n_nodes >= 2**32 or graph.edge_count >= 2**32:
        raise ResourceBudgetError('uint32 schema exceeded; explicit dtype/schema upgrade required')
    delta = _delta(delta_m)
    if not np.isfinite(delta): raise ValueError('UBODT requires a finite delta_m')
    binding = json.loads(graph.binding_json)
    if sources is not None:
        sources = list(sources)
        if any(not isinstance(x,Integral) or isinstance(x,(bool,np.bool_)) for x in sources):
            raise ValueError('source coverage must contain exact integer CSR rows')
    selected = None if sources is None else sorted(set(int(x) for x in sources))
    if selected is not None and (any(x < 0 or x >= graph.n_nodes for x in selected)):
        raise ValueError('source coverage outside graph')
    return UBManifest(SCHEMA, graph.graph_version, graph.version, binding.get('graph_files_sha256', {}),
                      array_sha(graph.node_ids), array_sha(graph.edge_ids), binding['geometry_order_sha256'],
                      array_sha(graph.weights), 'sha256', binding['crs'], 'm', delta,
                      'full' if selected is None and od_coverage is None else 'sample',
                      'all' if selected is None else 'listed', graph.n_nodes, graph.edge_count,
                      origin=origin or {'method':'self_dijkstra'}, sources=selected,
                      od_coverage=od_coverage)


def block_from_sssp(graph: CSRGraph, result) -> UBBlock:
    """Propagate first hops once in positive-distance order: O(r log r), not O(r*path)."""
    s = result.source_idx
    targets = np.flatnonzero(np.isfinite(result.dist))
    targets = targets[targets != s]
    # Arrays proportional to reached nodes; searchsorted maps parent to local row.
    first_node = np.empty(len(targets), dtype='<u4')
    first_edge = np.empty(len(targets), dtype='<u4')
    parents = result.pred_node[targets]
    for local in np.argsort(result.dist[targets], kind='stable'):
        v, p = int(targets[local]), int(parents[local])
        if p == s:
            first_node[local], first_edge[local] = v, result.pred_edge[v]
        else:
            parent_local = int(np.searchsorted(targets, p))
            if p < 0 or parent_local >= len(targets) or targets[parent_local] != p or result.dist[p] >= result.dist[v]:
                raise IntegrityError('invalid positive-weight predecessor tree')
            first_node[local], first_edge[local] = first_node[parent_local], first_edge[parent_local]
    return UBBlock(s, targets.astype('<u4'), first_node, parents.astype('<u4'), first_edge,
                   result.dist[targets].astype('<f8'))


def generate_ubodt_blocks(graph: CSRGraph, sources: Sequence[int], delta_m: float,
                          *, progress: bool = True) -> Iterator[UBBlock]:
    """Production fast path: one bounded vector block per source, no row-object list."""
    sources = np.asarray(sources, dtype=np.int64)
    if len(sources) and np.any(sources[1:] <= sources[:-1]):
        raise ValueError('sources must be unique ascending CSR rows')
    for result in dijkstra_all_sources(graph, delta=delta_m, sources=sources, progress=progress):
        yield block_from_sssp(graph, result)


def generate_ubodt(graph: Graph, sources: Sequence[int], delta_m: float) -> Iterator[UBRecord]:
    """Stream internal-index records; use generate_ubodt_blocks to avoid per-row IPC/I/O."""
    for b in generate_ubodt_blocks(graph, sources, delta_m):
        for i in range(len(b)):
            yield UBRecord(b.source, int(b.target[i]), int(b.next_n[i]), int(b.prev_n[i]),
                           int(b.next_e[i]), float(b.distance[i]))


class NpyAppender:
    """Unknown row count: reserve a fixed NPY v2 header, append, rewrite header only."""
    def __init__(self, path, dtype):
        self.dtype, self.count = np.dtype(dtype), 0
        self.stream = Path(path).open('xb')
        self._header()

    def _header(self):
        literal = repr(dict(descr=self.dtype.str, fortran_order=False, shape=(self.count,))).encode('ascii')
        size = 244  # magic/version/length=12, data aligned to 256 bytes
        if len(literal) + 1 > size: raise IntegrityError('NPY fixed header overflow')
        self.stream.seek(0)
        self.stream.write(b'\x93NUMPY\x02\x00' + struct.pack('<I', size) + literal + b' '*(size-len(literal)-1)+b'\n')

    def append(self, a):
        a = np.asarray(a, dtype=self.dtype)
        self.stream.write(a.tobytes(order='C'))
        self.count += len(a)

    def close(self):
        self._header()
        self.stream.flush()
        self.stream.close()


def _validate_block(b, manifest):
    if not isinstance(b.source, Integral) or not 0 <= b.source < manifest.n_nodes:
        raise IntegrityError('invalid source')
    n = len(b)
    for name in DTYPES:
        a = np.asarray(getattr(b, name))
        if a.ndim != 1 or len(a) != n: raise IntegrityError('column shape mismatch')
        if name != 'distance' and (a.dtype.kind not in 'iu' or np.any(a < 0) or np.any(a >= (manifest.n_edges if name == 'next_e' else manifest.n_nodes))):
            raise IntegrityError('invalid index column')
    if (np.any(b.target[1:] <= b.target[:-1]) or np.any(b.target == b.source) or
            not np.isfinite(b.distance).all() or np.any(b.distance <= 0) or np.any(b.distance > manifest.delta_m)):
        raise IntegrityError('duplicate/unsorted/self/nonpositive/over-delta record')


def write_ubodt(records: Iterator[UBRecord | UBBlock], manifest: UBManifest, out: Path,
                *, buffer_bytes: int = 16*1024**2, graph: CSRGraph | None = None) -> Path:
    """Exclusive new directory, bounded source blocks, final manifest only on success.

    Scalar records are buffered for one source up to buffer_bytes; vector blocks
    are the production path. NPY headers are finalized in place, no full-table
    concatenation or copy. A sample requires graph to certify suffix closure.
    """
    if buffer_bytes < 24: raise ResourceBudgetError('buffer_bytes must cover at least one record')
    if manifest.validation_status != 'incomplete': raise ValueError('fresh incomplete manifest required')
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    (out/'INCOMPLETE').write_text('not loadable until validated\n', encoding='utf-8')
    writers = {k:NpyAppender(out/(k+'.npy'), dtype) for k,dtype in DTYPES.items()}
    ptr = np.zeros(manifest.n_nodes+1, dtype='<u8')
    last, count = -1, 0
    def consume(b):
        nonlocal last, count
        _validate_block(b, manifest)
        if b.source <= last: raise IntegrityError('source blocks must be unique ascending')
        if sum(np.asarray(getattr(b,k)).nbytes for k in DTYPES) > buffer_bytes:
            raise ResourceBudgetError('single source exceeds buffer_bytes')
        if manifest.sources is not None and b.source not in coverage:
            raise IntegrityError('source not covered by manifest')
        for k,w in writers.items(): w.append(getattr(b,k))
        ptr[b.source+1] = len(b)
        count += len(b); last = b.source
    coverage = set(manifest.sources or [])
    pending, current = [], None
    try:
        for record in records:
            if isinstance(record, UBBlock):
                if pending: raise IntegrityError('do not mix scalar/vector streams')
                consume(record)
            elif isinstance(record, UBRecord):
                if current is not None and record.source != current:
                    cols = list(zip(*[(r.target,r.next_n,r.prev_n,r.next_e,r.distance_m) for r in pending]))
                    consume(UBBlock(current, *(np.asarray(col, dtype=DTYPES[k]) for k,col in zip(DTYPES,cols))))
                    pending = []
                current = record.source
                pending.append(record)
                if len(pending)*128 > buffer_bytes: raise ResourceBudgetError('scalar source buffer budget exceeded')
            else: raise TypeError('expected UBRecord or UBBlock')
        if pending:
            cols = list(zip(*[(r.target,r.next_n,r.prev_n,r.next_e,r.distance_m) for r in pending]))
            consume(UBBlock(current, *(np.asarray(col, dtype=DTYPES[k]) for k,col in zip(DTYPES,cols))))
    finally:
        for w in writers.values(): w.close()
    np.cumsum(ptr, out=ptr)
    with (out/'source_ptr.npy').open('xb') as f: np.save(f,ptr,allow_pickle=False)
    manifest.record_count = count
    publish_manifest(out, manifest, graph=graph)
    return out


def publish_manifest(out, manifest, *, graph=None):
    """Content/hash validation precedes publishing the sole completion marker."""
    out = Path(out)
    manifest.files = [dict(name=k+'.npy', dtype=('<u8' if k == 'source_ptr' else DTYPES[k]),
                           size_bytes=(out/(k+'.npy')).stat().st_size,
                           sha256=file_sha(out/(k+'.npy'))) for k in ('source_ptr', *DTYPES)]
    if graph is not None:
        temporary = UBStore(out, manifest, graph, cache_bytes=0)
        try:
            validate_contents(temporary)
            if manifest.scope == 'sample':
                from .query import reconstruct_route
                # Only declared recoverable ODs need closure. For source samples
                # without OD list, every stored row is declared recoverable.
                if manifest.od_coverage is not None:
                    pairs = manifest.od_coverage
                    for s,t in pairs:
                        if reconstruct_route(temporary,s,t) is None:
                            raise IntegrityError('declared sample OD is not recoverable')
                else:
                    for s in range(graph.n_nodes):
                        block = temporary.source_block(s)
                        for t in block['target']:
                            reconstruct_route(temporary,s,int(t))
                manifest.suffix_validation = 'all_declared_sample_paths_verified'
            else:
                manifest.suffix_validation = 'full_all_sources;runtime_each_step_verified'
        finally: temporary.close()
    else:
        if manifest.scope == 'sample': raise IntegrityError('sample publication needs graph/closure validation')
        raise IntegrityError('publication requires graph/content validation')
    manifest.validation_status = 'complete'
    with (out/'manifest.json').open('x', encoding='utf-8') as f:
        json.dump(asdict(manifest),f,ensure_ascii=False,indent=2,allow_nan=False)
        f.write('\n')
    # Keep the append-only INCOMPLETE marker as construction provenance; only
    # complete manifest controls open, avoiding destructive cleanup operations.


def _cache_budget(value):
    if not isinstance(value, Integral) or isinstance(value,(bool,np.bool_)) or value < 0:
        raise ResourceBudgetError('cache_bytes must be a nonnegative integer')
    return int(value)


class UBStore:
    """Read-only mapped columns with bounded optional LRU source copies."""
    def __init__(self, path, manifest, graph, *, cache_bytes):
        self.path, self.manifest, self.graph = Path(path), manifest, graph
        self.cache_bytes = _cache_budget(cache_bytes)
        self._cache, self._cache_used, self.cache_hits, self.cache_misses, self.evictions = OrderedDict(), 0, 0, 0, 0
        self.closed = False
        self.columns = {}
        try:
            for k in ('source_ptr',*DTYPES):
                self.columns[k] = np.load(self.path/(k+'.npy'), mmap_mode='r', allow_pickle=False)
        except Exception:
            self.close(); raise
        self.coverage = None if manifest.sources is None else frozenset(manifest.sources)
        self.od_coverage = None if manifest.od_coverage is None else frozenset(tuple(p) for p in manifest.od_coverage)

    def check_open(self):
        if self.closed: raise ValueError('UBStore is closed')

    def source_block(self, source):
        self.check_open()
        if source in self._cache:
            self.cache_hits += 1
            self._cache.move_to_end(source)
            return self._cache[source]
        self.cache_misses += 1
        a,b = map(int,self.columns['source_ptr'][source:source+2])
        views = {k:self.columns[k][a:b] for k in DTYPES}
        size = (b-a)*24
        if not self.cache_bytes or size == 0: return views
        if size > self.cache_bytes: raise ResourceBudgetError('source block exceeds configured cache budget; use cache_bytes=0 for mmap')
        while self._cache_used+size > self.cache_bytes:
            _, old = self._cache.popitem(last=False)
            self._cache_used -= sum(v.nbytes for v in old.values()); self.evictions += 1
        copied = MappingProxyType({k:np.frombuffer(a.tobytes(),dtype=a.dtype) for k,a in views.items()})
        self._cache[source] = copied; self._cache_used += size
        return copied

    def close(self):
        if getattr(self,'closed',False): return
        self._cache.clear()
        self._cache_used = 0
        for a in self.columns.values():
            if isinstance(a,np.memmap): a._mmap.close()
        self.columns.clear(); self.closed=True

    def __enter__(self): self.check_open(); return self
    def __exit__(self,*args): self.close()

    def stats(self):
        self.check_open()
        return dict(rows=self.manifest.record_count, delta_m=self.manifest.delta_m, scope=self.manifest.scope,
                    index='uint64 source_ptr + source-local target searchsorted',
                    logical_array_bytes=sum(a.nbytes for a in self.columns.values()),
                    cache_bytes=self.cache_bytes, cache_used=self._cache_used, cache_hits=self.cache_hits,
                    cache_misses=self.cache_misses, evictions=self.evictions,
                    resident_memory='mmap hot pages are OS managed; logical bytes are not RSS')


def validate_contents(store):
    """Bounded full column audit: sorted keys, range, direction, positivity, strict delta."""
    m,g,c = store.manifest,store.graph,store.columns
    p = c['source_ptr']
    if (p.dtype != np.dtype('<u8') or p.shape != (g.n_nodes+1,) or p[0] != 0 or
            int(p[-1]) != m.record_count or np.any(p[1:]<p[:-1])):
        raise IntegrityError('invalid uint64 source pointers')
    for k,dtype in DTYPES.items():
        if c[k].dtype != np.dtype(dtype) or c[k].shape != (m.record_count,):
            raise IntegrityError('column dtype/shape mismatch')
    # Do not iterate 624M Python records: each source is vector checked.
    # Empty source intervals have already been checked by the global pointer
    # and column shape checks. Visiting only populated intervals is essential
    # for small, explicitly scoped demonstration tables on the full city graph.
    for ordinal, source in enumerate(np.flatnonzero(p[1:] != p[:-1])):
        s = int(source)
        if ordinal and ordinal % 4096 == 0:
            from .official import trim_mapped_pages
            trim_mapped_pages(c)
        a,b = int(p[s]),int(p[s+1])
        block = UBBlock(s,*(c[k][a:b] for k in DTYPES))
        _validate_block(block,m)
        if len(block):
            e = block.next_e
            if np.any(e < g.index[s]) or np.any(e >= g.index[s+1]) or np.any(g.targets[e] != block.next_n):
                raise IntegrityError('first edge endpoint/source mismatch')
            if np.any(block.distance + SUFFIX_TOL_M < g.weights[e]):
                raise IntegrityError('distance shorter than first edge')
        if m.sources is not None and b>a and s not in store.coverage:
            raise IntegrityError('records outside declared source coverage')


def open_ubodt(path: Path, graph: Graph, *, cache_bytes: int) -> UBStore:
    """Verify graph/schema/files and all rows before mapped opening; errors never MISS."""
    if not isinstance(graph, CSRGraph): raise TypeError('only CSRGraph supported')
    _cache_budget(cache_bytes)
    path = Path(path)
    with (path/'manifest.json').open('r',encoding='utf-8') as f:
        raw = json.load(f)
    try:
        manifest = UBManifest(**raw)
    except (TypeError,ValueError) as e: raise IntegrityError('invalid manifest fields') from e
    if (manifest.schema_version != SCHEMA or manifest.validation_status != 'complete' or
            manifest.units != 'm' or manifest.dtype_endian != 'little' or
            manifest.scope not in {'full','sample'} or manifest.hash_algorithm != 'sha256' or
            manifest.distance_tol_m != DISTANCE_TOL_M or manifest.suffix_tol_m != SUFFIX_TOL_M or
            manifest.suffix_validation == 'pending' or not isinstance(manifest.record_count,int) or
            isinstance(manifest.record_count,bool) or manifest.record_count < 0):
        raise IntegrityError('unsupported/incomplete UBODT manifest')
    expected = manifest_for(graph,manifest.delta_m)
    for key in ('graph_version','csr_version','node_mapping_sha256','edge_mapping_sha256',
                'geometry_order_sha256','weights_sha256','crs','n_nodes','n_edges','graph_files_sha256'):
        if getattr(manifest,key) != getattr(expected,key): raise GraphVersionError('UBODT graph/mapping mismatch: '+key)
    if manifest.scope == 'full' and (manifest.sources is not None or manifest.od_coverage is not None or manifest.source_coverage != 'all'):
        raise IntegrityError('invalid full coverage')
    if manifest.scope == 'sample' and manifest.sources is None and manifest.od_coverage is None:
        raise IntegrityError('sample coverage must be explicit')
    if manifest.sources is not None:
        if (not isinstance(manifest.sources,list) or any(not isinstance(s,int) or isinstance(s,bool) or
                not 0<=s<graph.n_nodes for s in manifest.sources) or manifest.sources!=sorted(set(manifest.sources))):
            raise IntegrityError('invalid sample source list')
    if manifest.od_coverage is not None:
        if any(not isinstance(p,list) or len(p)!=2 or any(not isinstance(v,int) or isinstance(v,bool) or
                not 0<=v<graph.n_nodes for v in p) for p in manifest.od_coverage):
            raise IntegrityError('invalid sample OD coverage')
    wanted = {k+'.npy' for k in ('source_ptr',*DTYPES)}
    if len(manifest.files) != 6 or {f['name'] for f in manifest.files} != wanted:
        raise IntegrityError('missing/duplicate/unsafe file inventory')
    for info in manifest.files:
        file = path/info['name']
        key=info['name'][:-4]
        if info.get('dtype')!=('<u8' if key=='source_ptr' else DTYPES[key]):
            raise IntegrityError('file declared dtype mismatch')
        if file.stat().st_size != info['size_bytes'] or file_sha(file) != info['sha256']:
            raise IntegrityError('file size/hash mismatch: '+info['name'])
    store = UBStore(path,manifest,graph,cache_bytes=cache_bytes)
    try: validate_contents(store)
    except Exception: store.close(); raise
    return store
