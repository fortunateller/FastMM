"""Canonical shared network types (aliases, not duplicate definitions)."""

from .network.schema import Edge, GraphManifest, Network, NetworkData, Node
from .network.clean import CleanReport
from .network.topology import AuditReport, TopologyReport
from .network.split import SplitReport
from .network.graph_builder import CSRGraph, Graph
from .precompute import SSSPResult, UBRecord, UBODTRecord, UBManifest, UBStore, UBLookup, UBBatchLookup, UBStatus, RouteDistance
from .spatial import EdgeIndex, Candidate, ProjectionResult
from .hmm.viterbi import ViterbiResult
from .hmm.match import MatchResult

__all__ = ["Edge", "Node", "Network", "NetworkData", "GraphManifest", "CleanReport", "AuditReport", "TopologyReport", "SplitReport", "CSRGraph", "Graph", "SSSPResult", "UBRecord", "UBODTRecord", "UBManifest", "UBStore", "UBLookup", "UBBatchLookup", "UBStatus", "RouteDistance", "EdgeIndex", "Candidate", "ProjectionResult", "ViterbiResult", "MatchResult"]
