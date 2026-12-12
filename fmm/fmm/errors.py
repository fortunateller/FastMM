"""Public errors shared by the research modules."""


class FMMError(Exception):
    """Base error for invalid research inputs and artifacts."""


class SchemaError(FMMError, ValueError):
    """Input data violate the documented schema."""


class CRSVersionError(SchemaError):
    """CRS is unsafe or differs from the required graph CRS."""


class NetworkSchemaError(SchemaError):
    """Network fields, geometry, or topology references are invalid."""


class NetworkCRSError(NetworkSchemaError, CRSVersionError):
    """A network CRS failure, catchable using either public error family."""


class GraphVersionError(SchemaError):
    """Graph/cache versions, ID order or mapping context do not match."""


class IntegrityError(SchemaError):
    """A persisted graph or internal record fails integrity validation."""
