"""Pairwise metric projection. Offset follows stored geometry direction.

NumPy uses ragged segment arrays and grouped reductions, with first-segment
tie breaking (matching GEOS). Only chunk boundaries loop in vectorized paths.
Nonfinite/empty/non-LineString geometry yields invalid NaN outputs. A repeated
point LineString represents a zero-length polyline (GEOS cannot construct a
one-coordinate LineString).
"""
from dataclasses import dataclass
import operator

import numpy as np
import shapely
from shapely.geometry import Point


@dataclass(frozen=True)
class ProjectionResult:
    dist: np.ndarray
    offset: np.ndarray
    proj_x: np.ndarray
    proj_y: np.ndarray
    valid: np.ndarray


def _numpy_projection(x, y, lines):
    coords, owner = shapely.get_coordinates(lines, return_index=True)
    counts = shapely.get_num_coordinates(lines)
    a_pos = np.flatnonzero(owner[:-1] == owner[1:])
    group = owner[a_pos]
    a, b = coords[a_pos], coords[a_pos+1]
    vector = b-a
    length = np.hypot(vector[:, 0], vector[:, 1])
    # Normalize first, avoiding squared-length overflow/underflow.
    unit = np.divide(vector, length[:, None], out=np.zeros_like(vector), where=length[:, None] != 0)
    p = np.column_stack((x[group], y[group]))
    along = np.clip(np.sum((p-a)*unit, axis=1), 0, length)
    q = a+unit*along[:, None]
    distance = np.hypot(p[:, 0]-q[:, 0], p[:, 1]-q[:, 1])
    segment_counts = counts-1
    first = np.r_[0, np.cumsum(segment_counts)[:-1]]
    # Per-line cumulative length: do not subtract a city-scale global sum,
    # which loses local offset precision. Padded segment matrix, no Python loop.
    column = np.arange(len(length))-np.repeat(first, segment_counts)
    padded = np.zeros((len(lines), int(segment_counts.max())))
    padded[group, column] = length
    prefix = np.cumsum(padded, axis=1)-padded
    minimum = np.minimum.reduceat(distance, first)
    choice = np.minimum.reduceat(np.where(distance == minimum[group], np.arange(len(distance)), len(distance)), first)
    return distance[choice], prefix[group[choice], column[choice]]+along[choice], q[choice, 0], q[choice, 1]


def project_points_to_lines(px, py, lines, *, method="shapely_vectorized", chunk_size=100_000):
    if method not in {"shapely_loop", "shapely_vectorized", "numpy_segments"}:
        raise ValueError("unknown projection method")
    chunk_size = operator.index(chunk_size)
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    x, y = np.asarray(px, dtype=float), np.asarray(py, dtype=float)
    lines = np.asarray(lines, dtype=object)
    if x.ndim != 1 or x.shape != y.shape or x.shape != lines.shape:
        raise ValueError("px, py, lines must be equally sized 1-D arrays")
    n = len(x)
    arrays = np.full((4, n), np.nan)
    result = ProjectionResult(arrays[0], arrays[1], arrays[2], arrays[3], np.zeros(n, dtype=bool))
    lo = 0
    while lo < n:
        hi = min(lo+chunk_size, n)
        if method == 'numpy_segments':
            # Bound ragged padding to <=2M cells even if one line has many
            # more vertices than its neighbours. A single line is indivisible.
            maximum = int(shapely.get_num_coordinates(lines[lo:hi]).max(initial=0))
            hi = min(hi, lo+max(1, 2_000_000//max(1, maximum-1)))
        batch = lines[lo:hi]
        # has_z is rejected: these algorithms explicitly operate in metric XY.
        good = (shapely.get_type_id(batch) == 1) & ~shapely.is_empty(batch) & ~shapely.has_z(batch)
        coords, owner = shapely.get_coordinates(batch, return_index=True)
        bad = np.bincount(owner, weights=~np.isfinite(coords).all(axis=1), minlength=len(batch)) > 0
        good &= ~bad & np.isfinite(x[lo:hi]) & np.isfinite(y[lo:hi])
        rows = np.flatnonzero(good)+lo
        lo = hi
        if not len(rows):
            continue
        selected = lines[rows]
        if method == "numpy_segments":
            values = _numpy_projection(x[rows], y[rows], selected)
        elif method == "shapely_vectorized":
            points = shapely.points(x[rows], y[rows])
            offset = shapely.line_locate_point(selected, points)
            q = shapely.line_interpolate_point(selected, offset)
            values = shapely.distance(points, selected), offset, shapely.get_x(q), shapely.get_y(q)
        else:
            values = np.empty((4, len(rows)))
            for j, row in enumerate(rows):
                point = Point(x[row], y[row])
                line = lines[row]
                offset = line.project(point)
                q = line.interpolate(offset)
                values[:, j] = point.distance(line), offset, q.x, q.y
        finite = np.isfinite(np.asarray(values)).all(axis=0)
        values = np.asarray(values)
        result.dist[rows[finite]] = values[0, finite]
        result.offset[rows[finite]] = values[1, finite]
        result.proj_x[rows[finite]] = values[2, finite]
        result.proj_y[rows[finite]] = values[3, finite]
        result.valid[rows[finite]] = True
    return result


def project_point_to_many_lines(x, y, lines):
    return project_points_to_lines(np.full(len(lines), x), np.full(len(lines), y), lines)
