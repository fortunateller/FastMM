"""Read-only records for e=(id,s,t,geom,L), FMM paper equation (1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

import geopandas as gpd
import numpy as np
import pandas as pd
from numpy.typing import NDArray
from shapely.geometry import LineString, Point


@dataclass(frozen=True, slots=True)
class Edge:
    eid: int
    source: int
    target: int
    geometry: LineString
    length: float
    oneway: bool | None = None
    highway: str | None = None
    name: str | None = None
    osmid: int | str | None = None
    original_length_m: float | None = None
    original_oneway: str | None = None

    @property
    def length_m(self) -> float:
        return self.length

    @property
    def coords(self) -> NDArray[np.float64]:
        coords = np.array(self.geometry.coords, dtype=np.float64, copy=True)
        coords.flags.writeable = False
        return coords


@dataclass(frozen=True, slots=True)
class Node:
    nid: int
    x: float
    y: float


@dataclass(frozen=True, slots=True)
class GraphManifest:
    schema_version: str
    crs: str
    units: str
    node_count: int
    edge_count: int
    graph_files_sha256: Mapping[str, str]
    node_mapping_sha256: str
    edge_mapping_sha256: str
    geometry_order_sha256: str
    graph_version: str
    hash_algorithm: str = "sha256/int64-le-v1/wkb-le-2d-v1"
    validation_status: str = "validated"

    def __post_init__(self) -> None:
        object.__setattr__(self, "graph_files_sha256",
                           MappingProxyType(dict(self.graph_files_sha256)))


@dataclass(frozen=True, slots=True)
class NetworkData:
    edges: Mapping[int, Edge]
    nodes: Mapping[int, Node]
    srid: int
    node_id_to_index: Mapping[int, int] = field(default_factory=dict)
    node_index_to_id: tuple[int, ...] = ()
    edge_id_to_index: Mapping[int, int] = field(default_factory=dict)
    edge_index_to_id: tuple[int, ...] = ()
    manifest: GraphManifest | None = None
    diagnostics: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Copy before wrapping: mutations of caller-owned dictionaries cannot leak in.
        for name in ("edges", "nodes", "node_id_to_index", "edge_id_to_index", "diagnostics"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))

    def to_gdf(self) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
        """Return independent edge/node frames, preserving their feature order."""
        edges = list(self.edges.values())
        nodes = list(self.nodes.values())
        eg = gpd.GeoDataFrame({
            "id": pd.Series([e.eid for e in edges], dtype="int64"),
            "source": pd.Series([e.source for e in edges], dtype="int64"),
            "target": pd.Series([e.target for e in edges], dtype="int64"),
            "length_m": pd.Series([e.length for e in edges], dtype="float64"),
            "oneway": [e.original_oneway for e in edges],
            "highway": [e.highway for e in edges],
            "name": [e.name for e in edges],
            "osmid": pd.Series([e.osmid for e in edges], dtype="object"),
            "original_length_m": pd.Series([e.original_length_m for e in edges], dtype="float64"),
        }, geometry=[e.geometry for e in edges], crs=self.srid)
        ng = gpd.GeoDataFrame({
            "id": pd.Series([n.nid for n in nodes], dtype="int64"),
            "x": pd.Series([n.x for n in nodes], dtype="float64"),
            "y": pd.Series([n.y for n in nodes], dtype="float64"),
        }, geometry=[Point(n.x, n.y) for n in nodes], crs=self.srid)
        return eg, ng

    @classmethod
    def from_gdf(cls, edges_gdf: gpd.GeoDataFrame,
                 nodes_gdf: gpd.GeoDataFrame | None = None, *,
                 expected_crs: str | None = None, validate_schema: bool = True,
                 attributes_gdf: pd.DataFrame | None = None) -> NetworkData:
        """Validate in memory through the same boundary as load_network."""
        from .parser import _from_gdf
        return _from_gdf(edges_gdf, nodes_gdf, expected_crs=expected_crs,
                         validate_schema=validate_schema, attributes_gdf=attributes_gdf)


Network = NetworkData
