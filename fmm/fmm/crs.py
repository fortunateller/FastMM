"""Coordinate checks shared by input, matching and display boundaries."""
from pyproj import CRS

from .errors import NetworkCRSError


def metric_crs(value) -> CRS:
    """Require an EPSG projected CRS whose horizontal units are metres."""
    try:
        crs = CRS.from_user_input(value)
    except Exception as error:
        raise NetworkCRSError(f'Invalid CRS: {value}') from error
    if (not crs.is_projected or len(crs.axis_info) < 2 or
            any(axis.unit_conversion_factor != 1 for axis in crs.axis_info[:2]) or
            crs.to_epsg() is None):
        raise NetworkCRSError('An EPSG projected CRS with metre units is required')
    return crs
