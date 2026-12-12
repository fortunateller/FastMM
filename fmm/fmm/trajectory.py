"""Immutable shared observation contract from architecture/technical-plan §3.2.

Separate from the W10 calibration-only Trajectory. No routing or display code.
"""
from dataclasses import dataclass
from numbers import Integral
import re
import numpy as np
from .errors import SchemaError
from .crs import metric_crs


@dataclass(frozen=True, slots=True)
class SourceObservation:
    source_file: str
    source_line: int | None = None
    record_index: int | None = None
    point_index: int | None = None


@dataclass(frozen=True, slots=True)
class Trajectory:
    trajectory_id: int
    vehicle_id: str
    xy: np.ndarray
    utc_us: np.ndarray | None
    sources: tuple[SourceObservation, ...]
    crs: str
    graph_version: str
    dataset: str = ''
    synthetic: bool = False
    elapsed_s: np.ndarray | None = None

    def __post_init__(self):
        if (not isinstance(self.trajectory_id, Integral) or isinstance(self.trajectory_id, (bool,np.bool_))
                or not -(2**63) <= self.trajectory_id < 2**63):
            raise SchemaError('Trajectory ID must be an exact int64')
        xy = np.asarray(self.xy, dtype=np.float64)
        if xy.ndim != 2 or xy.shape[1:] != (2,) or len(xy)<2 or not np.isfinite(xy).all():
            raise SchemaError('Trajectory needs at least two finite XY observations')
        utc = None if self.utc_us is None else np.asarray(self.utc_us)
        if utc is not None:
            if utc.shape != (len(xy),) or utc.dtype.kind not in 'iu' or np.any(utc > np.iinfo(np.int64).max):
                raise SchemaError('UTC microseconds must be observation-aligned int64')
            if np.any(utc[1:] < utc[:-1]):
                raise SchemaError('Observation timestamps must be nondecreasing')
        object.__setattr__(self, 'crs', metric_crs(self.crs).to_string())
        if not re.fullmatch('[a-f0-9]{64}', self.graph_version):
            raise SchemaError('Explicit metric CRS and graph version required')
        if type(self.synthetic) is not bool:
            raise SchemaError('synthetic must be a boolean')
        if len(self.sources) != len(xy):
            raise SchemaError('Source keys must align with observations')
        for source in self.sources:
            if not isinstance(source, SourceObservation) or not source.source_file:
                raise SchemaError('Explicit source file required')
            for name, minimum in (('source_line', 1), ('record_index', 0), ('point_index', 0)):
                value = getattr(source, name)
                if value is not None and (not isinstance(value, Integral) or isinstance(value, bool) or value < minimum):
                    raise SchemaError(f'Invalid source {name}')
            if not self.synthetic and source.source_line is None and source.record_index is None:
                raise SchemaError('Real observations need a source line or record index')
        object.__setattr__(self, 'xy', np.frombuffer(xy.tobytes(), dtype=np.float64).reshape(-1,2))
        object.__setattr__(self, 'utc_us', None if utc is None else np.frombuffer(utc.astype(np.int64).tobytes(), dtype=np.int64))
        if self.elapsed_s is not None:
            elapsed = np.asarray(self.elapsed_s, dtype=np.float64)
            if (elapsed.shape != (len(xy),) or not np.isfinite(elapsed).all() or
                    elapsed[0] != 0 or np.any(elapsed[1:] < elapsed[:-1])):
                raise SchemaError('elapsed_s must start at zero and be finite and nondecreasing')
            if utc is not None and not np.allclose(elapsed, np.array([(int(v)-int(utc[0]))/1e6 for v in utc]), rtol=0, atol=1e-6):
                raise SchemaError('UTC and relative times disagree')
            object.__setattr__(self, 'elapsed_s', np.frombuffer(elapsed.tobytes(), dtype=np.float64))
        object.__setattr__(self, 'sources', tuple(self.sources))
