"""Conservative diagnostics and explicit, traceable in-memory derivations.

No projection, ID reassignment, geometric repair or approximate deduplication.
Untrusted manually constructed records can be audited without weakening parser.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from itertools import combinations
import math
from numbers import Integral
from typing import Any
import warnings

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

from ..errors import NetworkSchemaError
from .parser import ENDPOINT_TOLERANCE_M, _crs, _ids
from .schema import Edge, NetworkData



@dataclass(frozen=True)
class CleanReport:
    n_edges_before: int
    n_edges_after: int
    n_nodes_before: int
    n_nodes_after: int
    removed_self_loops: int
    removed_zero_length: int
    removed_invalid_geometry: int
    removed_duplicate_edges: int
    removed_isolated_nodes: int
    merged_duplicate_edges: list[tuple[int, int]]
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a detached, JSON-serializable report."""
        return asdict(self)


def _identity_frame(network: NetworkData) -> pd.DataFrame:
    for key, edge in network.edges.items():
        values = (key, edge.eid, edge.source, edge.target)
        if any(not isinstance(v, Integral) or isinstance(v, (bool, np.bool_)) for v in values):
            raise NetworkSchemaError("边ID/端点必须为精确整数，禁止隐式转换")
        if key != edge.eid:
            raise NetworkSchemaError("edges字典键与Edge.eid不一致")
    for key, node in network.nodes.items():
        if any(not isinstance(v, Integral) or isinstance(v, (bool, np.bool_)) for v in (key, node.nid)):
            raise NetworkSchemaError("节点ID必须为精确整数")
        if key != node.nid:
            raise NetworkSchemaError("nodes字典键与Node.nid不一致")
    # dtype is inferred from already checked integers; never cast bad strings/floats.
    data = {name: [getattr(e, attr) for e in network.edges.values()]
            for name, attr in (("id", "eid"), ("source", "source"), ("target", "target"))}
    frame = pd.DataFrame(data) if network.edges else pd.DataFrame({n: pd.Series(dtype="int64") for n in data})
    _ids(frame, ("id", "source", "target"), "clean.edges")
    node_ids = pd.DataFrame({"id": list(network.nodes)}) if network.nodes else pd.DataFrame({"id": pd.Series(dtype="int64")})
    _ids(node_ids, ("id",), "clean.nodes")
    missing = (set(frame.source) | set(frame.target)) - set(network.nodes)
    if missing:
        raise NetworkSchemaError(f"端点不在节点表：{sorted(missing)[:20]}")
    return frame


def _scan_geometry(records: list[Edge]) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict]:
    geometries = np.empty(len(records), dtype=object)
    for i, edge in enumerate(records):
        geometries[i] = edge.geometry if isinstance(edge.geometry, shapely.Geometry) else None
    types = shapely.get_type_id(geometries)
    nonempty = ~shapely.is_empty(geometries) & ~shapely.is_missing(geometries)
    is_line = types == 1
    lengths = shapely.length(geometries)
    coordinates, indices = shapely.get_coordinates(geometries, return_index=True)
    nonfinite = np.zeros(len(records), dtype=bool)
    if len(coordinates):
        nonfinite[np.unique(indices[~np.isfinite(coordinates).all(axis=1)])] = True
    dimensions_bad = shapely.has_z(geometries) | shapely.has_m(geometries)
    short_vertices = shapely.get_num_points(geometries) < 2
    # A finite collapsed LineString is its own zero-length category, even if GEOS
    # also calls it invalid. Removal reasons must not double-count that edge.
    zero = is_line & nonempty & ~nonfinite & ~dimensions_bad & np.isfinite(lengths) & (lengths <= 0)
    invalid = (~is_line | ~nonempty | nonfinite | dimensions_bad | short_vertices |
               ~np.isfinite(lengths) | (~shapely.is_valid(geometries) & ~zero))
    reasons = {}
    masks = {
        "not_linestring": ~is_line, "empty_or_missing": ~nonempty,
        "nonfinite_coordinates": nonfinite, "not_2d": dimensions_bad,
        "fewer_than_two_vertices": short_vertices,
        "invalid_geos": ~shapely.is_valid(geometries) & ~zero,
    }
    for i in np.flatnonzero(invalid):
        reasons[str(records[i].eid)] = [name for name, mask in masks.items() if mask[i]]
    return geometries, lengths, zero, {"mask": invalid, "reasons": reasons}


def _business_key(edge: Edge) -> tuple:
    # eid is identity, geometry is checked separately. ALL other record fields
    # participate; repeated osmid alone is never evidence of duplicate edges.
    result = tuple(getattr(edge, f.name) for f in fields(edge) if f.name not in {"eid", "geometry"})
    try:
        hash(result)
    except TypeError as exc:
        raise NetworkSchemaError("Edge业务属性必须是可比较的标量") from exc
    return result


def _largest_weak_component(nodes, edges) -> tuple[set[int], dict]:
    parent = {nid: nid for nid in nodes}
    sizes = {nid: 1 for nid in nodes}
    def find(nid):
        while parent[nid] != nid:
            parent[nid] = parent[parent[nid]]
            nid = parent[nid]
        return nid
    for e in edges:
        a, b = find(e.source), find(e.target)
        if a != b:
            if sizes[a] < sizes[b]: a, b = b, a
            parent[b] = a
            sizes[a] += sizes[b]
    groups = {}
    for nid in nodes:
        groups.setdefault(find(nid), []).append(nid)
    # dict insertion order is original node feature order; max keeps first tie.
    largest = max(groups.values(), key=len, default=[])
    return set(largest), {"computed": True, "weak_components": len(groups), "largest_nodes": len(largest),
                          "tie_break": "first_node_in_input_order"}


def _derive_subset(network: NetworkData, edges: dict, nodes: dict) -> NetworkData:
    """Reuse W6-T1 validation, mappings and exact fingerprint algorithm."""
    eg, ng = NetworkData(edges, nodes, network.srid).to_gdf()
    with warnings.catch_warnings():
        # These are original metadata warnings already carried by the input,
        # not new geometric repairs. Preserve them in parser diagnostics.
        warnings.filterwarnings("ignore", message="oneway=.*", category=UserWarning)
        validated = NetworkData.from_gdf(eg, ng, expected_crs=f"EPSG:{network.srid}")
    manifest = replace(validated.manifest, graph_files_sha256=(network.manifest.graph_files_sha256 if network.manifest else {}))
    return replace(validated, edges=edges, nodes=nodes, manifest=manifest,
                   diagnostics={**validated.diagnostics,
                                "oneway_true": sum(e.oneway is True for e in edges.values()),
                                "oneway_false": sum(e.oneway is False for e in edges.values()),
                                "oneway_unknown": sum(e.oneway is None for e in edges.values()),
                                "parent_graph_version": network.manifest.graph_version if network.manifest else None,
                                "input_file_hashes_scope": "parent_sources_not_persisted_derived_files"})


def clean_network(network: NetworkData, *, drop_self_loops: bool = False,
                  drop_zero_length: bool = False, min_length_m: float = 0.0,
                  dedup_edges: bool = False, dedup_strategy: str = 'keep_longest',
                  drop_isolated_nodes: bool = False, keep_largest_component: bool = False,
                  drop_invalid_geometry: bool = False) -> tuple[NetworkData, CleanReport]:
    """默认仅诊断；显式删除保留原ID，返回内存派生图及量化报告。

    Bad geometry is quarantined in the report by default, not silently repaired.
    Positive edges below min_length_m and approximate duplicates are never removed.
    Any changed graph requires new persisted mappings/index/UBODT before reuse.
    """
    options = dict(drop_self_loops=drop_self_loops, drop_zero_length=drop_zero_length,
                   min_length_m=min_length_m, dedup_edges=dedup_edges, dedup_strategy=dedup_strategy,
                   drop_isolated_nodes=drop_isolated_nodes, keep_largest_component=keep_largest_component,
                   drop_invalid_geometry=drop_invalid_geometry)
    for name, value in options.items():
        if name not in {"min_length_m", "dedup_strategy"} and not isinstance(value, bool):
            raise ValueError(f"{name}必须是bool")
    if isinstance(min_length_m, bool) or not isinstance(min_length_m, (int, float)) or not math.isfinite(min_length_m) or min_length_m < 0:
        raise ValueError("min_length_m必须有限且非负；阈值仅诊断")
    if dedup_strategy not in {"keep_longest", "keep_first", "keep_shortest"}:
        raise ValueError("dedup_strategy必须是keep_longest/keep_first/keep_shortest")
    _crs(gpd.GeoDataFrame(geometry=[], crs=f"EPSG:{network.srid}"), f"EPSG:{network.srid}")
    frame = _identity_frame(network)
    node_xy = np.asarray([(n.x, n.y) for n in network.nodes.values()], dtype=np.float64).reshape(-1, 2)
    if not np.isfinite(node_xy).all():
        raise NetworkSchemaError("节点含非有限坐标，不能猜测修复")
    records = list(network.edges.values())
    geometries, lengths, zero, invalid_info = _scan_geometry(records)
    invalid = invalid_info["mask"]
    good = ~invalid & ~zero
    ids = [e.eid for e in records]
    self_loops = [e.eid for e in records if e.source == e.target]
    short = [ids[i] for i in np.flatnonzero(good & (lengths < min_length_m))]
    original_nodes = set(network.nodes)
    initial_used = set(frame.source) | set(frame.target)
    isolated_before = [nid for nid in network.nodes if nid not in initial_used]
    weight_issues = []
    endpoint_issues = []
    for i in np.flatnonzero(good):
        e = records[i]
        if not isinstance(e.length, (int, float)) or not math.isfinite(e.length) or e.length <= 0 or not math.isclose(e.length, lengths[i], rel_tol=1e-9, abs_tol=1e-9):
            weight_issues.append(e.eid)
        coords = e.geometry.coords
        a, b = network.nodes[e.source], network.nodes[e.target]
        if (math.hypot(coords[0][0] - a.x, coords[0][1] - a.y) > ENDPOINT_TOLERANCE_M or
                math.hypot(coords[-1][0] - b.x, coords[-1][1] - b.y) > ENDPOINT_TOLERANCE_M):
            endpoint_issues.append(e.eid)
    # Only repeated endpoint groups need exact WKB/attribute and proximity checks.
    repeated = frame.duplicated(["source", "target"], keep=False).to_numpy()
    groups = {}
    for i in np.flatnonzero(repeated & good):
        e = records[i]
        groups.setdefault((e.source, e.target), []).append(i)
    exact_groups, parallel_groups, attribute_conflicts, near_pairs = [], [], [], []
    conflict_fields = []
    for indices in groups.values():
        by_geometry, by_exact = {}, {}
        for i in indices:
            wkb = shapely.to_wkb(records[i].geometry, byte_order=1, output_dimension=2)
            by_geometry.setdefault(wkb, []).append(i)
            by_exact.setdefault((wkb, _business_key(records[i])), []).append(i)
        exact_groups.extend(group for group in by_exact.values() if len(group) > 1)
        if len(by_geometry) > 1:
            parallel_groups.append([ids[i] for i in indices])
            representatives = [g[0] for g in by_geometry.values()]
            for a, b in combinations(representatives, 2):
                distance = float(shapely.hausdorff_distance(records[a].geometry, records[b].geometry))
                if distance < 1.0:
                    near_pairs.append({"eids": [ids[a], ids[b]], "hausdorff_m": distance})
        for group in by_geometry.values():
            if len({_business_key(records[i]) for i in group}) > 1:
                attribute_conflicts.append([ids[i] for i in group])
                differing = [f.name for f in fields(Edge) if f.name not in {"eid", "geometry"}
                             and len({getattr(records[i], f.name) for i in group}) > 1]
                conflict_fields.append({"eids": [ids[i] for i in group], "differing_fields": differing})
    bounds_arrays = [shapely.bounds(geometries[good])]
    if len(node_xy): bounds_arrays.append(np.column_stack((node_xy, node_xy)))
    populated = [a for a in bounds_arrays if len(a)]
    observed_bounds = None
    if populated:
        observed_bounds = [float(min(a[:, 0].min() for a in populated)), float(min(a[:, 1].min() for a in populated)),
                           float(max(a[:, 2].max() for a in populated)), float(max(a[:, 3].max() for a in populated))]
    removed = {}
    if drop_invalid_geometry:
        removed.update((ids[i], "invalid_geometry") for i in np.flatnonzero(invalid))
    if drop_zero_length:
        removed.update((ids[i], "zero_length") for i in np.flatnonzero(zero) if ids[i] not in removed)
    if drop_self_loops:
        removed.update((eid, "self_loop") for eid in self_loops if eid not in removed)
    merged = []
    if dedup_edges:
        for group in exact_groups:
            remaining = [i for i in group if ids[i] not in removed]
            if not remaining: continue
            if dedup_strategy == "keep_longest": keep = max(remaining, key=lambda i: lengths[i])
            elif dedup_strategy == "keep_shortest": keep = min(remaining, key=lambda i: lengths[i])
            else: keep = remaining[0]
            for i in remaining:
                if i != keep:
                    removed[ids[i]] = "duplicate_edge"
                    merged.append((ids[i], ids[keep]))
    kept_edges = {eid: e for eid, e in network.edges.items() if eid not in removed}
    used_after = {nid for e in kept_edges.values() for nid in (e.source, e.target)}
    isolated_after_edges = [nid for nid in network.nodes if nid not in used_after]
    removed_nodes = {nid: "isolated_node" for nid in isolated_after_edges} if drop_isolated_nodes else {}
    kept_nodes = {nid: n for nid, n in network.nodes.items() if nid not in removed_nodes}
    components = {"computed": False, "reason": "keep_largest_component=False; preserve_all_components"}
    if keep_largest_component:
        largest, components = _largest_weak_component(kept_nodes, kept_edges.values())
        for eid, e in list(kept_edges.items()):
            if e.source not in largest:
                removed[eid] = "outside_largest_weak_component"
                del kept_edges[eid]
        for nid in list(kept_nodes):
            if nid not in largest:
                removed_nodes[nid] = "outside_largest_weak_component"
                del kept_nodes[nid]
    # A later component filter can remove a dedup winner; report terminal mapping.
    final_merged = [(gone, keep) for gone, keep in merged if keep in kept_edges]
    unresolved = [eid for eid in set([ids[i] for i in np.flatnonzero(invalid | zero)] + weight_issues + endpoint_issues) if eid in kept_edges]
    changed = bool(removed or removed_nodes)
    if changed and unresolved:
        raise NetworkSchemaError(f"派生图仍含隔离/坏权重/方向异常eid，禁止发布：{sorted(unresolved)[:20]}；请先显式隔离剔除")
    result = _derive_subset(network, kept_edges, kept_nodes) if changed else network
    # Report every original merge pair, even if its winner is later filtered out.
    # Its final destination is then explicitly None in the transformation map.
    merge_lookup = dict(merged)
    transformations = {
        str(eid): {"new_eid": eid if eid in kept_edges else (merge_lookup.get(eid) if merge_lookup.get(eid) in kept_edges else None),
                   "reason": removed[eid],
                   "old_index": network.edge_id_to_index.get(eid),
                   "new_index": result.edge_id_to_index.get(eid if eid in kept_edges else merge_lookup.get(eid))}
        for eid in removed
    }
    details = {
        "policy": options, "changed": changed, "routing_ready": not unresolved,
        "invalid_geometry_strategy": "report_quarantine_only_by_default; explicit_drop_from_returned_graph; never_buffer_or_repair",
        "detected": {"self_loops": len(self_loops), "zero_length": int(zero.sum()),
                     "invalid_geometry": int(invalid.sum()), "positive_short_edges": len(short),
                     "exact_duplicate_groups": len(exact_groups), "exact_duplicate_extra_edges": sum(len(g)-1 for g in exact_groups),
                     "same_endpoint_groups": len(groups), "same_endpoint_extra_edges": sum(len(g)-1 for g in groups.values()),
                     "parallel_groups": len(parallel_groups), "parallel_edges": sum(len(g) for g in parallel_groups),
                     "same_geometry_attribute_conflict_groups": len(attribute_conflicts),
                     "hausdorff_under_1m_representative_pairs": len(near_pairs),
                     "isolated_nodes_before": len(isolated_before), "isolated_nodes_after_edge_rules": len(isolated_after_edges)},
        "self_loop_eids": self_loops, "zero_length_eids": [ids[i] for i in np.flatnonzero(zero)],
        "quarantined_eids": [ids[i] for i in np.flatnonzero(invalid)], "invalid_geometry_reasons": invalid_info["reasons"],
        "positive_short_eids": short, "exact_duplicate_groups": [[ids[i] for i in g] for g in exact_groups],
        "parallel_groups": parallel_groups, "same_geometry_attribute_conflicts": attribute_conflicts,
        "attribute_conflict_fields": conflict_fields,
        "near_geometry_pairs": near_pairs, "weight_mismatch_eids": weight_issues, "endpoint_mismatch_eids": endpoint_issues,
        "isolated_node_ids_before": isolated_before, "isolated_node_ids_after_edge_rules": isolated_after_edges,
        "removed_edge_reasons": {str(k): v for k, v in removed.items()},
        "removed_node_reasons": {str(k): v for k, v in removed_nodes.items()},
        "removed_component_edges": sum(v == "outside_largest_weak_component" for v in removed.values()),
        "removed_component_nodes": sum(v == "outside_largest_weak_component" for v in removed_nodes.values()),
        "components": components, "unresolved_eids": sorted(unresolved), "bounds": observed_bounds,
        "bounds_rounding_tolerance_m": 1e-6,
        "minimum_positive_length_m": float(lengths[good].min()) if good.any() else None,
        "total_length_m_before": float(lengths[good | zero].sum()),
        "total_length_m_after": float(lengths[np.array([eid in kept_edges for eid in ids], dtype=bool) & ~invalid].sum()),
        "parent_graph_version": network.manifest.graph_version if network.manifest else None,
        "graph_version_after": result.manifest.graph_version if result.manifest else None,
        "requires_rebuild_indexes_ubodt": changed, "id_reassigned": False,
        "edge_transformations": transformations,
        "retained_edge_index_changes": [
            [eid, network.edge_id_to_index.get(eid), result.edge_id_to_index.get(eid)]
            for eid in kept_edges if changed and network.edge_id_to_index.get(eid) != result.edge_id_to_index.get(eid)],
        "retained_node_index_changes": [
            [nid, network.node_id_to_index.get(nid), result.node_id_to_index.get(nid)]
            for nid in kept_nodes if changed and network.node_id_to_index.get(nid) != result.node_id_to_index.get(nid)],
        "retained_index_mapping": "identity" if not changed else "use_returned_network_bidirectional_maps; all_retained_eids_unchanged",
        "merged_pairs_with_retained_winner": final_merged,
        "node_subset_valid": set(kept_nodes).issubset(original_nodes),
        "exact_duplicate_definition": "same_source_target+exact_directed_2D_WKB+all_non_eid_Edge_attributes",
        "proximity_scope": "representative pairs of distinct exact geometries sharing source/target; not a citywide proximity search",
    }
    report = CleanReport(len(network.edges), len(result.edges), len(network.nodes), len(result.nodes),
                         sum(v == "self_loop" for v in removed.values()), sum(v == "zero_length" for v in removed.values()),
                         sum(v == "invalid_geometry" for v in removed.values()), sum(v == "duplicate_edge" for v in removed.values()),
                         sum(v == "isolated_node" for v in removed_nodes.values()), merged, details)
    return result, report
