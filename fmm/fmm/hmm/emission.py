"""FMM (2018) eq.11, PDF p11/printed p556: Gaussian density, no candidate sum.

Eq.12 is paper_sum; the local C++ uses log_product. Layer-wide positive
normalizers preserve fixed-length product optima but can change paper_sum.
Default here implements the paper density. Official omits its constant, which
preserves a fixed-sigma fixed-length product optimum. Do not conflate objectives.
"""
from __future__ import annotations
import math
import operator
import numpy as np
from scipy.special import logsumexp

LOG_SQRT_2PI = .5 * math.log(2 * math.pi)
UNDERFLOW_RATIO_1E308 = math.sqrt(-2 * math.log(1e-308))


def _inputs(dist, sigma):
    sigma = float(sigma)
    if not math.isfinite(sigma) or sigma <= 0:
        raise ValueError('sigma must be finite and positive metres')
    a = np.asarray(dist, dtype=np.float64)
    if np.any(~np.isfinite(a)) or np.any(a < 0):
        raise ValueError('distance must be finite and nonnegative metres')
    return a, sigma


def log_emission_probability(dist: float | np.ndarray, sigma: float) -> float | np.ndarray:
    """Log of eq.11; float64, finite nonnegative dist and finite sigma>0.

    Computes (dist/sigma/sqrt(2))**2, avoiding premature dist**2 overflow.
    dist=1e200,sigma=100 has a true log beyond float64 range: saturate at
    -finfo(float64).max, rather than fabricate a finite exact result or -inf.
    Extreme-range saturation can erase ordering; it is a numeric limit, not
    valid evidence for decoding those inputs. No exp/log round trip.
    """
    a,s = _inputs(dist, sigma)
    with np.errstate(over='ignore', under='ignore'):
        z = a / s / math.sqrt(2)
        q = z*z
        answer = -LOG_SQRT_2PI - math.log(s) - q
    answer = np.maximum(answer, -np.finfo(np.float64).max)
    return float(answer) if answer.ndim == 0 else answer


def emission_probability(dist: float | np.ndarray, sigma: float) -> float | np.ndarray:
    """Unnormalized-across-candidates Gaussian density (eq.11), units 1/metre.

    exp(-.5*(dist/sigma)**2)<1e-308 when dist/sigma>37.6615509145.
    This is the exponential threshold, not the density/IEEE exact-zero threshold
    (prefactor and subnormal rounding also matter). Very small values become 0.
    NaN/inf/negative dist and nonfinite/nonpositive sigma raise ValueError.
    float32 arrays promote to float64; empty arrays retain shape.
    """
    with np.errstate(under='ignore', over='ignore'):
        value = np.exp(log_emission_probability(dist, sigma))
    return float(value) if np.ndim(value) == 0 else value


def normalized_emission(dist: np.ndarray, sigma: float, *, axis: int = -1) -> np.ndarray:
    """Candidate-sum normalization for comparisons only; stable logsumexp.

    Empty arrays return empty arrays. Saturated extreme log values lose rank.
    """
    a,s = _inputs(dist, sigma)
    if a.ndim == 0: raise ValueError('normalization needs an array')
    # Validate axis even for empty inputs.
    axis = operator.index(axis)
    if not -a.ndim <= axis < a.ndim: raise ValueError('axis outside array dimensions')
    axis %= a.ndim
    if a.size == 0: return a.copy()
    logs = log_emission_probability(a,s)
    # Subtract max first, so saturated finite values cannot overflow logsumexp.
    shifted = logs - np.max(logs, axis=axis, keepdims=True)
    with np.errstate(under='ignore'):
        return np.exp(shifted-logsumexp(shifted,axis=axis,keepdims=True))
