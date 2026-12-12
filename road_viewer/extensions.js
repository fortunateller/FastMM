/**
 * Extension contracts for trajectories and map-matching results.
 * The comparison renderer lives in matching.js; this module defines contracts.
 * All input coordinates must be WGS84 [longitude, latitude] (NOT GCJ-02/BD-09).
 * Matching edge IDs refer to the source Shapefile `id` field.
 *
 * @typedef {{id: string, coordinates: Array<[number, number]>,
 *   timestamps?: Array<string|number>, properties?: Object}} TrajectoryData
 * @typedef {{trajectoryId: string, edgeIds: Array<number>,
 *   matchedCoordinates: Array<[number, number]>, properties?: Object}} MatchingResult
 * @typedef {{context: CanvasRenderingContext2D, width: number, height: number,
 *   zoom: number, project: function([number, number]): [number, number],
 *   unproject: function([number, number]): [number, number]}} RenderFrame
 * @typedef {{id: string, visible?: boolean, zIndex?: number,
 *   draw: function(RenderFrame): void, onRemove?: function(): void}} MapLayer
 */

export const EXTENSION_API_VERSION = 1;
/**
 * Matching comparison data is read from the local /api/matches API.
 * gpsCoordinates/matchedCoordinates/projectedCoordinates are WGS84.
 * projectedCoordinates are discrete per-observation points, NOT a road route.
 * pointEdgeIds/errorsM/timestamps/sourceLines align by observation index.
 * timestamps may be null; elapsedSeconds gives relative seconds when available.
 * sourceRecords/sourcePointIndices are zero-based file record and point indices.
 * pathEdgeIds preserve traversal order and repeats; errorsM use the projected metre CRS declared by metricCrs.
 * Batch v1 adds matched/reason/synthetic/dataset/sourceFiles and graphVersion.
 * Failed observations keep N entries; projection/eid/error entries are null,
 * with empty complete-path arrays. Null is not a road coordinate or edge ID.
 * /api/matches/{runId}/trajectories pages metadata; a GET by ID loads one segment.
 */
export const LAYER_KINDS = Object.freeze({
  TRAJECTORY: "trajectory",
  MATCHED_TRAJECTORY: "matched-trajectory",
  MATCHED_ROADS: "matched-roads",
});
