"""Directed multiedge graph backends with explicit, versioned CSR row order.

CSR is an adjacency list stored in arrays: duplicate (source,target) pairs are
never coalesced or summed. External IDs stay int64; lookup uses searchsorted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from numbers import Integral
from pathlib import Path
import struct
from typing import Literal
import zipfile

import networkx as nx
import numpy as np
import shapely

from ..errors import GraphVersionError, IntegrityError, NetworkSchemaError
from .clean import clean_network
from .schema import Network, NetworkData

ARRAY_NAMES = ("node_ids", "index", "targets", "weights", "edge_ids",
               "node_network_indices", "edge_network_indices")
SCHEMA = "bishe-csr-1.0.0"


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash_array(array):
    return hashlib.sha256(array.tobytes(order="C")).hexdigest()


def _int_dtype(maximum):
    return np.int32 if maximum <= np.iinfo(np.int32).max else np.int64


def _exact_ints(values):
    # Integer-only collection before NumPy conversion avoids float promotion
    # and rounding when external IDs exceed 2**53.
    return np.fromiter(values, dtype=np.int64)


def _input(network):
    _, report = clean_network(network)
    if not report.details["routing_ready"]:
        raise NetworkSchemaError("未解决的几何/端点/权重问题，拒绝构图")
    edges = list(network.edges.values())
    input_nodes = _exact_ints(network.nodes)
    edge_ids = _exact_ints(e.eid for e in edges)
    sources = _exact_ints(e.source for e in edges)
    targets = _exact_ints(e.target for e in edges)
    weights = np.fromiter((e.length for e in edges), dtype=np.float64)
    combined = np.concatenate((np.column_stack((sources, targets)).ravel(), input_nodes))
    _, first = np.unique(combined, return_index=True)
    canonical_nodes = combined[np.sort(first)]
    geometry_hash = hashlib.sha256()
    for e in edges:
        geometry_hash.update(struct.pack("<qqq", e.eid, e.source, e.target))
        wkb = shapely.to_wkb(e.geometry, byte_order=1, output_dimension=2)
        geometry_hash.update(struct.pack("<Q", len(wkb)))
        geometry_hash.update(wkb)
    node_geometry_hash = hashlib.sha256()
    for node in network.nodes.values():
        node_geometry_hash.update(struct.pack("<qdd", node.nid, node.x, node.y))
    nh, eh, gh = _hash_array(canonical_nodes), _hash_array(edge_ids), geometry_hash.hexdigest()
    crs = f"EPSG:{network.srid}"
    # Exactly W6-T1's graph-version algorithm, independently recomputed.
    version = hashlib.sha256(json.dumps([crs, nh, eh, gh, node_geometry_hash.hexdigest()], separators=(",", ":")).encode()).hexdigest()
    if network.manifest is not None:
        m = network.manifest
        if (m.graph_version != version or m.node_mapping_sha256 != nh or m.edge_mapping_sha256 != eh or
                m.geometry_order_sha256 != gh or m.crs != crs or m.units != "m" or
                m.node_count != len(input_nodes) or m.edge_count != len(edges)):
            raise GraphVersionError("输入manifest与实际图/ID/方向/顺序不一致")
        if (tuple(canonical_nodes) != network.node_index_to_id or tuple(edge_ids) != network.edge_index_to_id or
                len(network.node_id_to_index) != len(input_nodes) or len(network.edge_id_to_index) != len(edges)):
            raise GraphVersionError("输入双向索引顺序与图不一致")
        ni = _exact_ints(network.node_id_to_index.get(int(v), -1) for v in canonical_nodes)
        ei = _exact_ints(network.edge_id_to_index.get(int(v), -1) for v in edge_ids)
        if not np.array_equal(ni, np.arange(len(input_nodes))) or not np.array_equal(ei, np.arange(len(edges))):
            raise GraphVersionError("输入反向索引与图不一致")
    binding = {"schema": SCHEMA, "graph_version": version, "crs": crs, "units": "m",
               "node_count": len(input_nodes), "edge_count": len(edges),
               "network_node_mapping_sha256": nh, "network_edge_mapping_sha256": eh,
               "geometry_order_sha256": gh, "node_geometry_sha256": node_geometry_hash.hexdigest(),
               "network_weights_sha256": _hash_array(weights),
               "node_order": "sorted_external_id", "edge_order": "source_row_then_original_feature_order",
               "network_order": "source_then_target_first_seen_then_isolated_input_order",
               "graph_files_sha256": dict(network.manifest.graph_files_sha256) if network.manifest else {}}
    return edges, canonical_nodes, edge_ids, sources, targets, weights, binding


@dataclass(frozen=True, slots=True)
class CSRGraph:
    n_nodes: int
    node_ids: np.ndarray
    index: np.ndarray
    targets: np.ndarray
    weights: np.ndarray
    edge_ids: np.ndarray
    node_network_indices: np.ndarray
    edge_network_indices: np.ndarray
    binding_json: str
    version: str = field(init=False)

    def __post_init__(self):
        if not isinstance(self.n_nodes, Integral) or isinstance(self.n_nodes, (bool, np.bool_)) or self.n_nodes < 0:
            raise IntegrityError("n_nodes必须为非负整数")
        for name in ARRAY_NAMES:
            array = getattr(self, name)
            if not isinstance(array, np.ndarray) or array.ndim != 1:
                raise IntegrityError(f"{name}必须为一维numpy数组")
            expected = (np.dtype("float64"),) if name == "weights" else ((np.dtype("int64"),) if name in {"node_ids", "edge_ids"} else (np.dtype("int32"), np.dtype("int64")))
            if array.dtype not in expected:
                raise IntegrityError(f"{name} dtype错误：{array.dtype}")
            # Immutable bytes backing prevents callers re-enabling write flags.
            object.__setattr__(self, name, np.frombuffer(array.tobytes(order="C"), dtype=array.dtype))
        n, m = int(self.n_nodes), len(self.edge_ids)
        if (len(self.node_ids) != n or len(self.index) != n+1 or
                any(len(getattr(self, k)) != m for k in ("targets", "weights", "edge_network_indices")) or
                len(self.node_network_indices) != n):
            raise IntegrityError("CSR数组长度不一致")
        if (self.index[0] != 0 or self.index[-1] != m or np.any(self.index[1:] < self.index[:-1]) or
                np.any(self.index < 0) or np.any(self.targets < 0) or np.any(self.targets >= n)):
            raise IntegrityError("CSR指针/目标索引越界或不单调")
        if (not np.isfinite(self.weights).all() or np.any(self.weights <= 0) or
                np.any(self.node_ids[1:] <= self.node_ids[:-1]) or len(np.unique(self.edge_ids)) != m):
            raise IntegrityError("CSR权重/排序节点/唯一边ID非法")
        if (not np.array_equal(np.sort(self.node_network_indices), np.arange(n)) or
                not np.array_equal(np.sort(self.edge_network_indices), np.arange(m))):
            raise IntegrityError("Network与CSR桥接映射必须为完整置换")
        try:
            binding = json.loads(self.binding_json)
            if (binding["schema"] != SCHEMA or binding["units"] != "m" or
                    binding["node_count"] != n or binding["edge_count"] != m or
                    binding["node_order"] != "sorted_external_id" or
                    binding["edge_order"] != "source_row_then_original_feature_order" or
                    not isinstance(binding["crs"], str) or not binding["crs"].startswith("EPSG:")):
                raise ValueError("不支持的图元数据")
            for key in ("graph_version", "geometry_order_sha256", "node_geometry_sha256",
                        "network_node_mapping_sha256", "network_edge_mapping_sha256", "network_weights_sha256"):
                if len(binding[key]) != 64 or any(c not in "0123456789abcdef" for c in binding[key]):
                    raise ValueError("哈希非法")
        except (KeyError, ValueError, TypeError) as exc:
            raise IntegrityError("CSR binding_json缺失或不符合schema") from exc
        # Bridges must actually reconstruct the declared canonical mappings.
        node_back = np.argsort(self.node_network_indices)
        edge_back = np.argsort(self.edge_network_indices)
        if (_hash_array(self.node_ids[node_back]) != binding["network_node_mapping_sha256"] or
                _hash_array(self.edge_ids[edge_back]) != binding["network_edge_mapping_sha256"] or
                _hash_array(self.weights[edge_back]) != binding["network_weights_sha256"]):
            raise IntegrityError("桥接映射或权重与原图指纹不一致")
        object.__setattr__(self, "binding_json", _json(binding))
        descriptor = {"binding": binding, "arrays": self.array_manifest()}
        object.__setattr__(self, "version", hashlib.sha256(_json(descriptor).encode()).hexdigest())

    @property
    def graph_version(self):
        return json.loads(self.binding_json)["graph_version"]

    @property
    def node_count(self):
        return self.n_nodes

    @property
    def edge_count(self):
        return len(self.edge_ids)

    def node_indices(self, ids):
        """Exact external IDs -> CSR rows, vectorized; unknown IDs raise KeyError."""
        values = np.asarray(ids)
        if values.dtype.kind not in "iu" or (values.dtype.kind == "u" and len(values.ravel()) and values.max() >= 2**63):
            raise ValueError("节点ID必须为int64范围的精确整数")
        values = values.astype(np.int64, copy=False)
        indices = np.searchsorted(self.node_ids, values)
        if np.any(indices >= self.n_nodes):
            raise KeyError("未知节点ID")
        if np.any(self.node_ids[indices] != values):
            raise KeyError("未知节点ID")
        return indices

    def neighbors(self, node_idx: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if not isinstance(node_idx, Integral) or isinstance(node_idx, (bool, np.bool_)):
            raise ValueError("node_idx必须为整数")
        if node_idx < 0 or node_idx >= self.n_nodes:
            raise KeyError(node_idx)
        a, b = self.index[node_idx:node_idx+2]
        return self.targets[a:b], self.weights[a:b], self.edge_ids[a:b]

    def array_manifest(self):
        return {name: {"dtype": getattr(self, name).dtype.str, "shape": list(getattr(self, name).shape),
                       "nbytes": getattr(self, name).nbytes, "sha256": _hash_array(getattr(self, name))}
                for name in ARRAY_NAMES}


Graph = CSRGraph | nx.MultiDiGraph


def to_networkx(network: NetworkData, *, weight: str = 'length') -> nx.MultiDiGraph:
    """保留全部节点及eid重边，几何用坐标元组；仅支持几何米长权重。"""
    if weight not in {"length", "length_m"}:
        raise ValueError("weight仅支持length或length_m（几何米长）")
    edges, _, _, _, _, _, binding = _input(network)
    graph = nx.MultiDiGraph()
    graph.graph.update(binding, backend="networkx", version=binding["graph_version"], weight=weight)
    graph.add_nodes_from((n.nid, {"x": n.x, "y": n.y}) for n in network.nodes.values())
    for e in edges:
        graph.add_edge(e.source, e.target, key=e.eid, eid=e.eid, length=e.length, length_m=e.length,
                       geometry_coords=tuple(e.geometry.coords), highway=e.highway, name=e.name)
    graph.version = binding["graph_version"]
    graph.node_count = len(network.nodes)
    graph.edge_count = len(edges)
    return nx.freeze(graph)


def to_csr(network: NetworkData) -> CSRGraph:
    """按排序外部节点ID构造保留重边的CSR，打印七数组实际字节数。"""
    edges, canonical, eids, sources, targets, weights, binding = _input(network)
    n, m = len(canonical), len(edges)
    node_ids = np.sort(canonical)
    source_indices = np.searchsorted(node_ids, sources)
    target_indices = np.searchsorted(node_ids, targets)
    order = np.argsort(source_indices, kind="stable")
    index = np.empty(n+1, dtype=_int_dtype(m))
    index[0] = 0
    np.cumsum(np.bincount(source_indices, minlength=n), out=index[1:])
    graph = CSRGraph(n, node_ids, index, target_indices[order].astype(_int_dtype(max(n-1, 0))), weights[order], eids[order],
                     np.argsort(canonical, kind="stable").astype(_int_dtype(max(n-1, 0))),
                     order.astype(_int_dtype(max(m-1, 0))), _json(binding))
    for name in ARRAY_NAMES:
        a = getattr(graph, name)
        print(f"CSR {name}: dtype={a.dtype}, nbytes={a.nbytes}, MiB={a.nbytes/1024**2:.6f}", flush=True)
    print(f"CSR total array payload: {sum(getattr(graph,k).nbytes for k in ARRAY_NAMES)} bytes", flush=True)
    return graph


def build_graph(network: Network, *, backend: Literal['networkx', 'csr'] = 'networkx') -> Graph:
    """保留全节点、平行边、eid和映射；无效权重抛SchemaError。"""
    if backend == "networkx":
        return to_networkx(network)
    if backend == "csr":
        return to_csr(network)
    raise ValueError("backend必须为networkx或csr")


def save_csr(graph: CSRGraph, path: str) -> None:
    """独占新.npz文件保存数组及图/表示指纹，禁止覆盖。"""
    dest = Path(path)
    if dest.suffix.lower() != ".npz":
        raise ValueError("CSR缓存扩展名必须为.npz")
    manifest = {"schema": SCHEMA, "binding": json.loads(graph.binding_json), "csr_version": graph.version,
                "arrays": graph.array_manifest()}
    # Exclusive file creation is also safe against check/create races.
    with dest.open("xb") as stream:
        np.savez_compressed(stream, **{name: getattr(graph, name) for name in ARRAY_NAMES},
                            manifest_json=np.array(_json(manifest)))


def load_csr(path: str, *, expected_graph_version: str | None = None) -> CSRGraph:
    """不允许pickle；校验结构/哈希/桥接顺序及可选预期原图版本。"""
    src = Path(path)
    # Keep OS-level missing/permission errors, distinguish corrupt cache errors.
    with src.open("rb") as stream:
        try:
            with np.load(stream, allow_pickle=False) as data:
                if set(data.files) != {*ARRAY_NAMES, "manifest_json"} or len(data.files) != len(ARRAY_NAMES)+1:
                    raise IntegrityError("CSR缓存字段缺失/额外/重复")
                raw = data["manifest_json"]
                if raw.ndim != 0 or raw.dtype.kind != "U":
                    raise IntegrityError("manifest_json必须为Unicode标量")
                manifest = json.loads(str(raw.item()))
                if manifest["schema"] != SCHEMA:
                    raise IntegrityError("CSR缓存schema不支持")
                arrays = {name: data[name] for name in ARRAY_NAMES}
                graph = CSRGraph(len(arrays["node_ids"]), **arrays, binding_json=_json(manifest["binding"]))
                if graph.array_manifest() != manifest["arrays"] or graph.version != manifest["csr_version"]:
                    raise IntegrityError("CSR缓存数组哈希/表示指纹不一致")
        except IntegrityError:
            raise
        except (ValueError, KeyError, TypeError, EOFError, zipfile.BadZipFile) as exc:
            raise IntegrityError("CSR缓存损坏或schema非法") from exc
    if expected_graph_version is not None and graph.graph_version != expected_graph_version:
        raise GraphVersionError("CSR缓存不属于预期原图版本")
    return graph
