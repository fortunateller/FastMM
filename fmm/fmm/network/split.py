"""Indexed unsplit-vertex diagnostics and explicitly evidenced subdivision.

Proximity is not topology. Detection never authorizes connectivity changes.
Only exact existing endpoint nodes with caller-supplied topology evidence may
be reused; no snapping, planar noding, reverse-edge expansion or file writes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import math
from numbers import Integral

import numpy as np
from scipy.spatial import cKDTree
from shapely.geometry import LineString

from ..errors import NetworkSchemaError
from .clean import _derive_subset, clean_network
from .schema import NetworkData


@dataclass(frozen=True)
class SplitReport:
    n_edges_before: int
    n_edges_after: int
    n_nodes_before: int
    n_nodes_after: int
    n_split_edges: int
    dropped_zero_segments: list[dict]
    id_mapping: dict[int, list[int]]
    details: dict

    def to_dict(self) -> dict:
        return asdict(self)


def _validate(network):
    _, report = clean_network(network)
    if not report.details["routing_ready"]:
        raise NetworkSchemaError("未解决的几何/端点/权重问题，拒绝打断诊断或发布")


def _incidence(network):
    counts = {}
    for e in network.edges.values():
        for nid in {e.source, e.target}:
            counts[nid] = counts.get(nid, 0) + 1
    return counts


def find_unsplit_intersections(network: NetworkData, *, tol: float = 0.5) -> list[dict]:
    """Return interior-vertex/other-edge-endpoint candidates within tol metres.

    Each record carries eid, vertex_index, coord, node_id, distance_m and
    needs_review=True. Own source/target and isolated nodes are excluded.
    Input/vertex/node order determines output order, including ambiguous ties.
    cKDTree queries are batched to bound intermediate neighbour-list memory.
    """
    if isinstance(tol, bool) or not isinstance(tol, (int, float)) or not math.isfinite(tol) or tol < 0:
        raise ValueError("tol必须为有限非负米数")
    _validate(network)
    counts = _incidence(network)
    ids = [nid for nid in network.nodes if nid in counts]
    if not ids:
        return []
    xy = np.array([(network.nodes[n].x, network.nodes[n].y) for n in ids], dtype=np.float64)
    tree = cKDTree(xy)
    result, batch = [], []

    def flush():
        if not batch:
            return
        points = np.array([item[2] for item in batch], dtype=np.float64)
        neighbours = tree.query_ball_point(points, r=tol, return_sorted=True)
        for (edge, index, coord), candidates in zip(batch, neighbours):
            for j in candidates:
                nid = ids[j]
                if nid in {edge.source, edge.target}:
                    continue
                distance = math.hypot(coord[0] - xy[j, 0], coord[1] - xy[j, 1])
                if distance <= tol:
                    result.append({"eid": edge.eid, "vertex_index": index,
                                   "coord": list(coord), "node_id": nid,
                                   "distance_m": distance, "needs_review": True})
        batch.clear()

    for edge in network.edges.values():
        coords = edge.geometry.coords
        for i in range(1, len(coords)-1):
            batch.append((edge, i, tuple(coords[i])))
            if len(batch) >= 8192:
                flush()
    flush()
    return result


def split_edges_at_nodes(network: NetworkData, hits: list[dict]) -> tuple[NetworkData, SplitReport]:
    """Subdivide exact, evidenced existing-node hits; otherwise reject.

    Every hit must include topology_confirmed=True and nonempty evidence:str
    describing independently verified OSM connectivity/level or a fixture.
    Proximity alone, stale hits, ambiguous IDs and snapping are rejected.
    First segment keeps eid; subsequent IDs start at max(eid)+1 (int64).
    Existing endpoint nodes are reused, so node IDs never need allocation.
    """
    _validate(network)
    counts = _incidence(network)
    selected = {}
    evidence = []
    for hit in hits:
        if hit.get("topology_confirmed") is not True or not isinstance(hit.get("evidence"), str) or not hit["evidence"].strip():
            raise NetworkSchemaError("命中仅为候选；必须提供topology_confirmed=True及独立拓扑evidence")
        for key in ("eid", "node_id", "vertex_index"):
            if not isinstance(hit.get(key), Integral) or isinstance(hit[key], (bool, np.bool_)):
                raise NetworkSchemaError(f"{key}必须为精确整数")
        eid, nid, i = (int(hit[k]) for k in ("eid", "node_id", "vertex_index"))
        if eid not in network.edges or nid not in network.nodes:
            raise NetworkSchemaError("命中引用不存在的边/节点")
        edge, node = network.edges[eid], network.nodes[nid]
        coords = edge.geometry.coords
        if i <= 0 or i >= len(coords)-1 or nid in {edge.source, edge.target} or nid not in counts:
            raise NetworkSchemaError("命中必须为中间顶点及其他边的端点")
        if tuple(hit.get("coord", ())) != tuple(coords[i]):
            raise NetworkSchemaError("命中坐标已过期或不属于指定顶点")
        if tuple(coords[i]) != (node.x, node.y):
            raise NetworkSchemaError("容差命中不得自动吸附；需要精确同坐标及独立拓扑依据")
        cuts = selected.setdefault(eid, {})
        if i in cuts and cuts[i] != nid:
            raise NetworkSchemaError("同一顶点匹配多个节点ID，歧义拒绝")
        cuts[i] = nid
        evidence.append({"eid": eid, "vertex_index": i, "node_id": nid, "evidence": hit["evidence"]})

    before_length = math.fsum(e.geometry.length for e in network.edges.values())
    new_edges, mapping, dropped = {}, {}, []
    next_id = max(network.edges, default=-1) + 1
    for eid, edge in network.edges.items():
        if eid not in selected:
            new_edges[eid] = edge
            mapping[eid] = [eid]
            continue
        coords = list(edge.geometry.coords)
        cuts = [(0, edge.source), *sorted(selected[eid].items()), (len(coords)-1, edge.target)]
        segments = []
        for (a, source), (b, target) in zip(cuts, cuts[1:]):
            geometry = LineString(coords[a:b+1])
            if geometry.length == 0:
                if source != target:
                    raise NetworkSchemaError("零长段连接不同节点ID，不能静默丢弃连接")
                dropped.append({"parent_eid": eid, "start_index": a, "end_index": b, "node_id": source})
                continue
            segments.append((source, target, geometry))
        if not segments:
            raise NetworkSchemaError("打断后没有正长度段")
        mapping[eid] = []
        for j, (source, target, geometry) in enumerate(segments):
            new_id = eid if j == 0 else next_id
            if j:
                if next_id >= 2**63:
                    raise NetworkSchemaError("新eid超出int64范围")
                next_id += 1
            new_edges[new_id] = replace(edge, eid=new_id, source=source, target=target,
                                        geometry=geometry, length=float(geometry.length))
            mapping[eid].append(new_id)
    if selected:
        # Parent length is provenance, not a claimed length of each child.
        # Validate child geometry/length_m without comparing it to parent length,
        # then restore the exact original records and explicitly label the scope.
        children = {new_id for eid in selected for new_id in mapping[eid]}
        validation_edges = {eid: replace(e, original_length_m=None) if eid in children else e
                            for eid, e in new_edges.items()}
        validated = _derive_subset(network, validation_edges, dict(network.nodes))
        derived = replace(validated, edges=new_edges,
                          diagnostics={**validated.diagnostics,
                                       "original_length_m_scope": "parent edge provenance on split children; not child weight"})
    else:
        derived = network
    after_length = math.fsum(e.geometry.length for e in derived.edges.values())
    if not math.isclose(before_length, after_length, rel_tol=1e-12, abs_tol=1e-8):
        raise NetworkSchemaError("打断改变了总几何长度")
    details = {"changed": bool(selected), "total_length_m_before": before_length,
               "total_length_m_after": after_length,
               "length_relative_error": abs(after_length-before_length)/before_length if before_length else 0.,
               "new_nodes": 0, "node_policy": "reuse_existing_exact_endpoint_nodes",
               "parent_graph_version": network.manifest.graph_version if network.manifest else None,
               "graph_version": derived.manifest.graph_version if derived.manifest else None,
               "requires_index_ubodt_rebuild": bool(selected), "evidence": evidence,
               "node_id_mapping": "identity_all_nodes_retained",
               "node_index_to_id_before": list(network.node_index_to_id),
               "node_index_to_id_after": list(derived.node_index_to_id),
               "edge_index_to_id_before": list(network.edge_index_to_id),
               "edge_index_to_id_after": list(derived.edge_index_to_id)}
    return derived, SplitReport(len(network.edges), len(derived.edges), len(network.nodes),
                                len(derived.nodes), len(selected), dropped, mapping, details)
