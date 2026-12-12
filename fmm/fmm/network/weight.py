"""Geometry-metre baseline and explicitly hypothetical travel-time extension.

Every returned float64 array follows NetworkData.edges feature order, never
CSR slot order. No input, graph record, cache or reverse-movement rule changes.
"""

from __future__ import annotations

import logging
import math
from numbers import Real
from types import MappingProxyType

import numpy as np
import pandas as pd
import shapely
from shapely.geometry import LineString

from ..errors import NetworkSchemaError
from .clean import clean_network
from .schema import NetworkData

LOGGER = logging.getLogger(__name__)

# Engineering assumptions requested by W7-T3, NOT measured speeds or paper data.
# Unlisted classes (including *_link) use default_speed_kmh, not a guessed parent.
ASSUMED_SPEEDS_KMH = MappingProxyType({
    "motorway": 100., "trunk": 80., "primary": 60., "secondary": 50.,
    "tertiary": 40., "residential": 30., "service": 20., "living_street": 10.,
})


def _readonly(values):
    return np.frombuffer(np.asarray(values, dtype=np.float64).tobytes(), dtype=np.float64)


def _deviations(actual, reference):
    """Relative error denominator is recomputed geometric length (metres)."""
    actual, reference = np.asarray(actual, dtype=np.float64), np.asarray(reference, dtype=np.float64)
    if actual.shape != reference.shape or actual.ndim != 1:
        raise ValueError("长度数组必须为同形状一维数组")
    if not np.isfinite(actual).all() or not np.isfinite(reference).all() or np.any(reference <= 0):
        raise NetworkSchemaError("交叉验证长度必须有限，几何基准必须为正")
    absolute = np.abs(actual-reference)
    relative = absolute/reference
    return {"n": len(actual), "denominator": "recomputed geometric length in metres",
            "max_absolute_m": float(absolute.max()) if len(actual) else None,
            "median_absolute_m": float(np.median(absolute)) if len(actual) else None,
            "p99_absolute_m": float(np.percentile(absolute, 99)) if len(actual) else None,
            "max_relative": float(relative.max()) if len(actual) else None,
            "median_relative": float(np.median(relative)) if len(actual) else None,
            "p99_relative": float(np.percentile(relative, 99)) if len(actual) else None}


def geometric_length(geometry) -> float:
    """有限二维正长LineString的几何长度；坐标米制须由调用方CRS保证。"""
    if (not isinstance(geometry, LineString) or geometry.is_empty or geometry.has_z or shapely.has_m(geometry) or
            not np.isfinite(np.asarray(geometry.coords)).all() or not geometry.is_valid):
        raise NetworkSchemaError("几何必须为有限二维有效LineString")
    length = float(geometry.length)
    if not math.isfinite(length) or length <= 0:
        raise NetworkSchemaError("几何长度必须有限且为正")
    return length


def compute_lengths(network: NetworkData) -> np.ndarray:
    """校验米制图并重算原边顺序float64米长，记录与Edge.length的偏差。"""
    _, report = clean_network(network)
    if not report.details["routing_ready"]:
        raise NetworkSchemaError("未解决的几何/方向/权重问题，拒绝发布权重")
    edges = list(network.edges.values())
    field = np.fromiter((e.length for e in edges), dtype=np.float64)
    if any(isinstance(e.length, (bool, np.bool_)) for e in edges):
        raise NetworkSchemaError("Edge.length不得为布尔值")
    lengths = np.asarray(shapely.length(np.array([e.geometry for e in edges], dtype=object)), dtype=np.float64)
    stats = _deviations(field, lengths)
    LOGGER.info("Edge.length cross-check: max_relative=%s median_relative=%s p99_relative=%s n=%s",
                stats["max_relative"], stats["median_relative"], stats["p99_relative"], stats["n"])
    if not np.allclose(field, lengths, rtol=1e-9, atol=1e-9):
        raise NetworkSchemaError(f"Edge.length与几何长度不一致：{stats}")
    return _readonly(lengths)


def _road_class(value):
    if value is None or value is pd.NA or (isinstance(value, Real) and math.isnan(value)):
        return "<missing>"
    if not isinstance(value, str):
        raise NetworkSchemaError("highway必须为字符串或缺失；不猜测列表/其他类型")
    return value.strip().lower() or "<missing>"


def _positive_speed(value, name):
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, Real) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name}必须为有限正数，单位km/h")
    return float(value)


def _speed_policy(default_speed_kmh, speed_by_class):
    default = _positive_speed(default_speed_kmh, "default_speed_kmh")
    speeds = dict(ASSUMED_SPEEDS_KMH)
    if speed_by_class is not None:
        if not isinstance(speed_by_class, dict):
            raise ValueError("speed_by_class必须为dict或None")
        seen = set()
        for key, value in speed_by_class.items():
            if not isinstance(key, str) or not key.strip() or key.strip().lower() == "<missing>":
                raise ValueError("速度覆盖键必须为非空道路等级字符串，缺失走默认值")
            normalized = key.strip().lower()
            if normalized in seen:
                raise ValueError("速度覆盖存在归一化后重复的道路等级")
            seen.add(normalized)
            speeds[normalized] = _positive_speed(value, f"speed_by_class[{key}]")
    return default, speeds


def compute_travel_time(network: NetworkData, *, default_speed_kmh: float = 40.0, speed_by_class: dict[str, float] | None = None) -> np.ndarray:
    """返回原边顺序的估算秒数；速度表及覆盖均是工程假设，非实测/论文数据。"""
    default, table = _speed_policy(default_speed_kmh, speed_by_class)
    lengths = compute_lengths(network)
    speeds = np.fromiter((table.get(_road_class(e.highway), default) for e in network.edges.values()), dtype=np.float64)
    with np.errstate(over="ignore", under="ignore", divide="ignore", invalid="ignore"):
        times = lengths * 3.6 / speeds
    if not np.isfinite(times).all() or np.any(times <= 0):
        raise ValueError("估算时间溢出或下溢为0，请检查长度与经验速度")
    return _readonly(times)


def build_weights(network: NetworkData, mode: str = 'length', **kwargs) -> np.ndarray:
    """默认返回几何米长；travel_time为独立经验速度扩展，返回估算秒数。"""
    if mode == "length":
        if kwargs:
            raise TypeError("length模式不接受速度或其他参数")
        return compute_lengths(network)
    if mode == "travel_time":
        return compute_travel_time(network, **kwargs)
    raise ValueError("mode必须为length或travel_time")
