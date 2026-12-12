"""Strict parser for already expanded directed edges; never projects or repairs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import warnings
from typing import Mapping

import geopandas as gpd
import numpy as np
import pandas as pd
from pandas.api.types import is_bool_dtype, is_integer_dtype, is_numeric_dtype
from pyproj import CRS
import shapely

from ..errors import NetworkCRSError, NetworkSchemaError
from .schema import Edge, GraphManifest, Network, NetworkData, Node

ENDPOINT_TOLERANCE_M = 0.01


def _bad(message: str, mask: pd.Series) -> None:
    raise NetworkSchemaError(
        f"{message}，条数={int(mask.sum())}，索引(前20)={mask.index[mask].tolist()[:20]}"
    )


def _ids(frame: pd.DataFrame, columns: tuple[str, ...], label: str) -> None:
    for col in columns:
        if col not in frame:
            raise NetworkSchemaError(f"{label}缺少必需字段 {col}")
        s = frame[col]
        if not is_integer_dtype(s.dtype) or is_bool_dtype(s.dtype):
            raise NetworkSchemaError(f"{label}.{col} 必须为整数dtype，实际为 {s.dtype}；禁止静默转换")
        if s.isna().any():
            _bad(f"{label}.{col} 含空ID", s.isna())
        if len(s) and (int(s.min()) < -(2**63) or int(s.max()) >= 2**63):
            raise NetworkSchemaError(f"{label}.{col} 超出int64范围")
    if frame["id"].duplicated().any():
        _bad(f"{label}.id 重复", frame["id"].duplicated(keep=False))


def _crs(frame: gpd.GeoDataFrame, expected: str | None) -> CRS:
    if frame.crs is None:
        raise NetworkCRSError("缺少CRS；必须提供米制投影坐标系")
    crs = CRS(frame.crs)
    if crs.is_geographic:
        raise NetworkCRSError("必须先投影：FMM 不做投影变换，度制坐标会导致 -r/-e/--delta 单位错误")
    if not crs.is_projected or len(crs.axis_info) < 2 or any(
        a.unit_conversion_factor != 1.0 for a in crs.axis_info[:2]
    ):
        raise NetworkCRSError("必须使用以米为单位的投影坐标系")
    if expected is not None and crs != CRS(expected):
        raise NetworkCRSError(f"投影CRS不符：{crs.to_string()} != {expected}")
    if crs.to_epsg() is None:
        raise NetworkCRSError("NetworkData.srid需要可识别的EPSG投影代码")
    return crs


def _geometry(frame: gpd.GeoDataFrame, kind: str) -> None:
    bad = frame.geometry.isna() | frame.geometry.is_empty | (frame.geom_type != kind)
    if bad.any():
        _bad(f"几何必须是非空{kind}；类型={frame.geom_type.value_counts(dropna=False).to_dict()}", bad)
    bad = ~frame.geometry.is_valid | frame.geometry.has_z | pd.Series(
        shapely.has_m(frame.geometry.array), index=frame.index)
    if bad.any():
        _bad("几何必须有效且为二维", bad)
    if not np.isfinite(shapely.get_coordinates(frame.geometry.array)).all():
        raise NetworkSchemaError("几何含非有限坐标")


def read_oneway(edges_gdf: pd.DataFrame) -> pd.Series:
    """Interpret original OSM attributes without changing already directed edges.

    True: yes/true/1/-1; False: no/false/0; NA: missing/reversible.
    The -1 and reversible indices/counts are explicit in Series.attrs and warnings.
    """
    values = edges_gdf.get("oneway", pd.Series(pd.NA, index=edges_gdf.index))
    normalized = values.map(lambda v: None if pd.isna(v) else str(v).strip().lower())
    allowed = {"yes", "true", "1", "1.0", "-1", "-1.0", "no", "false", "0", "0.0", "reversible", ""}
    bad = normalized.notna() & ~normalized.isin(allowed)
    if bad.any():
        _bad(f"未知oneway取值 {normalized[bad].unique().tolist()}", bad)
    result = pd.Series(pd.NA, index=edges_gdf.index, dtype="boolean", name="oneway")
    result.loc[normalized.isin(["yes", "true", "1", "1.0", "-1", "-1.0"])] = True
    result.loc[normalized.isin(["no", "false", "0", "0.0"])] = False
    reverse = normalized.isin(["-1", "-1.0"])
    reversible = normalized.eq("reversible")
    result.attrs.update({
        "reverse_count": int(reverse.sum()),
        "reverse_indices": tuple(normalized.index[reverse].tolist()),
        "reversible_count": int(reversible.sum()),
        "reversible_indices": tuple(normalized.index[reversible].tolist()),
        "missing_count": int((normalized.isna() | normalized.eq("")).sum()),
        "policy": "already_directed_no_geometry_reversal_no_edge_expansion",
    })
    if reverse.any():
        warnings.warn(f"oneway='-1' 条数={int(reverse.sum())}：仅记录原属性；已展开有向边不再反转或补边",
                      UserWarning, stacklevel=2)
    if reversible.any():
        warnings.warn(f"oneway='reversible' 条数={int(reversible.sum())}：时间方向未知，保留为NA",
                      UserWarning, stacklevel=2)
    return result


def _length_diagnostics(frame: pd.DataFrame, lengths: np.ndarray, warn: bool) -> dict:
    stats = {}
    for field in ("length_m", "length", "original_length_m"):
        if field not in frame:
            continue
        s = frame[field]
        # original_length_m is optional metadata in a to_gdf round trip.
        present = s.notna() if field == "original_length_m" else pd.Series(True, index=s.index)
        if not is_numeric_dtype(s.dtype) or is_bool_dtype(s.dtype):
            raise NetworkSchemaError(f"{field}必须是有限正数米长")
        vals = s.to_numpy(dtype=np.float64, na_value=np.nan)
        bad = present.to_numpy() & (~np.isfinite(vals) | (vals <= 0))
        if bad.any():
            _bad(f"{field}含空值/非有限/非正长度", pd.Series(bad, index=frame.index))
        relative = np.abs(vals[present] - lengths[present]) / lengths[present]
        stats[field] = {
            "count": int(present.sum()),
            "max_relative_deviation": float(relative.max()) if len(relative) else None,
            "median_relative_deviation": float(np.median(relative)) if len(relative) else None,
        }
        if warn and len(relative) and np.median(relative) > 0.01:
            warnings.warn(f"{field}与几何长度中位相对偏差={np.median(relative):.6%}>1%，请检查单位/源长度",
                          UserWarning, stacklevel=2)
    return stats


def _join_attributes(edges: gpd.GeoDataFrame, attributes: pd.DataFrame | None) -> gpd.GeoDataFrame:
    if attributes is None:
        return edges
    _ids(attributes, ("id", "source", "target"), "attributes")
    if set(attributes.id) != set(edges.id):
        raise NetworkSchemaError("原属性表与算法边表id集合不一致，必须一对一关联")
    attrs = attributes.set_index("id").loc[edges.id]
    for name in ("source", "target"):
        if not np.array_equal(attrs[name].to_numpy(), edges[name].to_numpy()):
            raise NetworkSchemaError(f"原属性表{name}与算法边表不一致")
    result = edges.copy()
    for name in ("oneway", "highway", "name", "osmid"):
        if name in attrs:
            result[name] = attrs[name].to_numpy()
    if "length" in attrs:
        result["original_length_m"] = attrs["length"].to_numpy()
    return result


def _optional(value):
    return None if pd.isna(value) else value


def _mapping_hash(ids: tuple[int, ...]) -> str:
    # Order implicitly defines the consecutive internal index.
    return hashlib.sha256(np.asarray(ids, dtype="<i8").tobytes()).hexdigest()


def _from_gdf(edges: gpd.GeoDataFrame, nodes: gpd.GeoDataFrame | None, *,
              expected_crs: str, validate_schema: bool,
              attributes_gdf: pd.DataFrame | None = None,
              file_hashes: Mapping[str, str] | None = None) -> NetworkData:
    crs = _crs(edges, expected_crs)
    _ids(edges, ("id", "source", "target"), "edges")
    _geometry(edges, "LineString")
    edges = _join_attributes(edges, attributes_gdf)
    lengths = edges.geometry.length.to_numpy()
    if not (np.isfinite(lengths) & (lengths > 0)).all():
        raise NetworkSchemaError("几何米长必须有限且大于0")
    length_stats = _length_diagnostics(edges, lengths, validate_schema)
    geometries = edges.geometry.array
    start = shapely.get_point(geometries, 0)
    end = shapely.get_point(geometries, -1)
    sx, sy, tx, ty = (shapely.get_x(start), shapely.get_y(start), shapely.get_x(end), shapely.get_y(end))
    # Official importer assigns each source, then target, in physical edge order.
    # Both columns have already passed integer/null/int64-range validation.
    # Explicit safe promotion prevents mixed uint64/int64 -> float64 rounding.
    endpoint_ids = np.column_stack((edges.source.to_numpy(dtype=np.int64),
                                    edges.target.to_numpy(dtype=np.int64))).reshape(-1)
    endpoint_xy = np.column_stack((sx, sy, tx, ty)).reshape(-1, 2)
    official_node_order = tuple(int(v) for v in pd.unique(endpoint_ids))
    inferred = nodes is None
    if nodes is None:
        endpoints = pd.DataFrame({"id": endpoint_ids, "x": endpoint_xy[:, 0], "y": endpoint_xy[:, 1]})
        unique = endpoints.drop_duplicates("id", keep="first").set_index("id")
        references = unique.loc[endpoint_ids, ["x", "y"]].to_numpy()
        if (np.linalg.norm(references - endpoint_xy, axis=1) > ENDPOINT_TOLERANCE_M).any():
            raise NetworkSchemaError("同一节点ID对应不一致的几何端点；省略节点表无法安全推导")
        nodes = gpd.GeoDataFrame(unique.reset_index(),
                                geometry=gpd.points_from_xy(unique.x, unique.y), crs=crs)
    _crs(nodes, expected_crs)
    _ids(nodes, ("id",), "nodes")
    _geometry(nodes, "Point")
    node_x = shapely.get_x(nodes.geometry.array)
    node_y = shapely.get_y(nodes.geometry.array)
    for field, actual in (("x", node_x), ("y", node_y)):
        if field in nodes:
            s = nodes[field]
            if not is_numeric_dtype(s.dtype) or is_bool_dtype(s.dtype):
                raise NetworkSchemaError(f"nodes.{field}必须是有限数值")
            values = s.to_numpy(dtype=np.float64, na_value=np.nan)
            if not np.isfinite(values).all() or (np.abs(values - actual) > ENDPOINT_TOLERANCE_M).any():
                raise NetworkSchemaError(f"nodes.{field}与节点Point几何不一致或非有限")
    missing = set(official_node_order) - set(nodes.id)
    if missing:
        raise NetworkSchemaError(f"端点不在节点表：条数={len(missing)}，ID(前20)={sorted(missing)[:20]}")
    xy_lookup = pd.DataFrame({"x": node_x, "y": node_y}, index=nodes.id)
    references = xy_lookup.loc[endpoint_ids].to_numpy()
    errors = np.linalg.norm(references - endpoint_xy, axis=1).reshape(-1, 2).max(axis=1)
    if (errors > ENDPOINT_TOLERANCE_M).any():
        _bad("有向几何起终点与source/target不一致；拒绝静默反转", pd.Series(errors > ENDPOINT_TOLERANCE_M, index=edges.index))
    oneway = read_oneway(edges)
    raw_oneway = edges.get("oneway", pd.Series(None, index=edges.index, dtype=object)).tolist()
    metadata = {name: edges.get(name, pd.Series(None, index=edges.index, dtype=object)).tolist()
                for name in ("highway", "name", "osmid", "original_length_m")}
    if "original_length_m" not in edges and "length" in edges:
        metadata["original_length_m"] = edges["length"].tolist()
    edge_records = {}
    geometry_hash = hashlib.sha256()
    for i, (eid, source, target, geometry) in enumerate(zip(edges.id, edges.source, edges.target, geometries)):
        eid, source, target = int(eid), int(source), int(target)
        flag = oneway.iloc[i]
        raw = _optional(raw_oneway[i])
        edge_records[eid] = Edge(
            eid, source, target, geometry, float(lengths[i]),
            None if pd.isna(flag) else bool(flag),
            _optional(metadata["highway"][i]), _optional(metadata["name"][i]),
            _optional(metadata["osmid"][i]), _optional(metadata["original_length_m"][i]),
            None if raw is None else str(raw),
        )
        geometry_hash.update(struct.pack("<qqq", eid, source, target))
        wkb = shapely.to_wkb(geometry, byte_order=1, output_dimension=2)
        geometry_hash.update(struct.pack("<Q", len(wkb)))
        geometry_hash.update(wkb)
    node_records = {int(nid): Node(int(nid), float(x), float(y)) for nid, x, y in zip(nodes.id, node_x, node_y)}
    node_seen = set(official_node_order)
    node_order = official_node_order + tuple(nid for nid in node_records if nid not in node_seen)
    edge_order = tuple(edge_records)
    nh, eh, gh = _mapping_hash(node_order), _mapping_hash(edge_order), geometry_hash.hexdigest()
    # Coordinates of isolated nodes also belong to the graph fingerprint.
    node_geometry_hash = hashlib.sha256()
    for n in node_records.values():
        node_geometry_hash.update(struct.pack("<qdd", n.nid, n.x, n.y))
    version = hashlib.sha256(json.dumps([crs.to_string(), nh, eh, gh, node_geometry_hash.hexdigest()],
                                        separators=(",", ":")).encode()).hexdigest()
    diagnostics = {
        "node_count": len(node_records), "edge_count": len(edge_records),
        "official_import_node_count": len(official_node_order), "nodes_inferred": inferred,
        "total_length_m": float(lengths.sum()), "length_deviations": json.dumps(length_stats, sort_keys=True),
        "endpoint_max_error_m": float(errors.max()) if len(errors) else 0.0,
        "oneway_true": int(oneway.sum()), "oneway_false": int((~oneway).sum()),
        "oneway_unknown": int(oneway.isna().sum()), "oneway_reverse": oneway.attrs["reverse_count"],
        "oneway_reversible": oneway.attrs["reversible_count"], "oneway_missing": oneway.attrs["missing_count"],
        "attributes_supplied": attributes_gdf is not None, "direction_policy": oneway.attrs["policy"],
        "length_warning_enabled": validate_schema,
    }
    manifest = GraphManifest("1.0.0", crs.to_string(), "m", len(node_records), len(edge_records),
                             file_hashes or {}, nh, eh, gh, version)
    return NetworkData(edge_records, node_records, int(crs.to_epsg()),
                       {nid: i for i, nid in enumerate(node_order)}, node_order,
                       {eid: i for i, eid in enumerate(edge_order)}, edge_order, manifest, diagnostics)


def _file_hashes(paths: list[Path]) -> dict[str, str]:
    result = {}
    for path in paths:
        sidecars = sorted(path.parent.glob(path.stem + ".*")) if path.suffix.lower() == ".shp" else [path]
        for part in sidecars:
            if part.is_file():
                with part.open("rb") as stream:
                    result[str(part.resolve())] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def load_network(edges: str | Path, nodes: str | Path | None = None, *,
                 expected_crs: str | None = None, validate_schema: bool = True,
                 attributes_path: str | Path | None = None) -> Network:
    """Read and validate an already directed metric network without modifying it.

    IDs must have integer dtype. Geographic/non-metric CRS, invalid geometry,
    duplicate IDs, missing endpoints and misdirected geometry are always rejected.
    validate_schema=False suppresses only the >1% length-deviation warnings.
    Optional original attributes join one-to-one by id; their geometry is ignored.
    """
    paths = [Path(p) for p in (edges, nodes, attributes_path) if p is not None]
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(path)
    before = _file_hashes(paths)
    edge_frame = gpd.read_file(edges)
    node_frame = gpd.read_file(nodes) if nodes is not None else None
    attrs = gpd.read_file(attributes_path, ignore_geometry=True) if attributes_path is not None else None
    result = _from_gdf(edge_frame, node_frame, expected_crs=expected_crs,
                       validate_schema=validate_schema, attributes_gdf=attrs, file_hashes=before)
    if before != _file_hashes(paths):
        raise NetworkSchemaError("读取期间输入文件SHA-256发生变化；拒绝返回混合版本")
    return result
