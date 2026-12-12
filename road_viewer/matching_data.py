"""Read-only adapters for viewer batches and legacy single-trajectory results."""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import re
import threading
from batch_data import BatchStore


class MatchingStore:
    FILES = ("summary.json", "overlay_wgs84.geojson", "sample_points.csv", "match.csv")

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.cache = {}
        self.lock = threading.Lock()
        self.batches = BatchStore()

    def batch_path(self, run_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
            raise ValueError("无效的结果名称。")
        path = (self.root/run_id).resolve()
        if path.parent != self.root or not path.is_dir():
            raise FileNotFoundError("结果目录不存在。")
        return path

    def list_trajectories(self, run_id, *, page=1, page_size=20, status='all',region='all',road_type='all',interval='all',error_band='all'):
        return self.batches.list_page(self.batch_path(run_id),page=page,page_size=page_size,status=status,
                                     region=region,road_type=road_type,interval=interval,error_band=error_band)

    def directory(self, run_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
            raise ValueError("无效的结果名称。")
        path = (self.root / run_id).resolve()
        if path.parent != self.root or not path.is_dir():
            raise FileNotFoundError("结果目录不存在。")
        for name in self.FILES:
            file = path / name
            if file.resolve().parent != path:
                raise ValueError("结果文件必须位于本次实验目录中。")
            if not file.is_file():
                raise ValueError(f"结果不完整，缺少 {name}。")
        return path

    def list_runs(self):
        items = []
        if self.root.is_dir():
            for path in sorted(self.root.iterdir()):
                if path.is_dir() and (path/'viewer_manifest.json').is_file():
                    try:
                        manifest = self.batches.manifest(path)
                        first = manifest['trajectories'][0]
                        items.append(dict(runId=path.name,trajectoryId=first['trajectoryId'],
                            title=manifest['title'],batch=True,trajectoryCount=len(manifest['trajectories']),
                            pointCount=sum(r['pointCount'] for r in manifest['trajectories']),state='ready'))
                    except (ValueError,FileNotFoundError,KeyError,TypeError,OSError) as error:
                        items.append(dict(runId=path.name,state='error',message=str(error)))
                    continue
                if not path.is_dir() or not (path / "fmm_config.xml").is_file():
                    continue
                try:
                    data = self.get(path.name, "1")
                    items.append({"runId": path.name, "trajectoryId": data["trajectoryId"],
                                  "vehicleId": data["vehicleId"], "pointCount": len(data["gpsCoordinates"]),
                                  "firstTime": data["timestamps"][0], "state": "ready"})
                except (ValueError, FileNotFoundError, KeyError, TypeError, OSError) as error:
                    items.append({"runId": path.name, "state": "error", "message": str(error)})
        return {"runs": items}

    def get(self, run_id, trajectory_id):
        batch_path = self.batch_path(run_id)
        if (batch_path/'viewer_manifest.json').is_file():
            return self.batches.get(batch_path,trajectory_id)
        path = self.directory(run_id)
        signature = tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in (path / n for n in self.FILES))
        with self.lock:
            cached = self.cache.get(run_id)
            if cached is None or cached[0] != signature:
                data = self.read(path)
                self.cache[run_id] = (signature, data)
            else:
                data = cached[1]
        if str(data["trajectoryId"]) != trajectory_id:
            raise FileNotFoundError("该实验中没有这条轨迹。")
        return data

    @staticmethod
    def read(path):
        summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
        inspection = summary["inspection"]
        sample_info = inspection["sample"]
        trajectory_id = str(sample_info["trajectory_id"])
        from pyproj import CRS
        metric_crs = CRS(inspection['network']['crs'])
        if (not metric_crs.is_projected or metric_crs.to_epsg() is None or
                any(a.unit_conversion_factor!=1 for a in metric_crs.axis_info[:2])):
            raise ValueError('结果需要以米为单位的 EPSG 投影。')
        with (path / "sample_points.csv").open(encoding="utf-8-sig", newline="") as stream:
            points = list(csv.DictReader(stream))
        with (path / "match.csv").open(encoding="utf-8-sig", newline="") as stream:
            records = list(csv.DictReader(stream, delimiter=";"))
        if len(records) != 1 or records[0]["id"] != trajectory_id:
            raise ValueError("当前适配器需要一份单轨迹样例结果。")
        record = records[0]
        if not record["cpath"] or not record["mgeom"]:
            raise ValueError("轨迹没有完整匹配路径，可继续浏览背景路网。")
        features = json.loads((path / "overlay_wgs84.geojson").read_text(encoding="utf-8"))["features"]
        geometries = {}
        for feature in features:
            if str(feature["properties"]["trajectory_id"]) == trajectory_id:
                kind = feature["properties"]["kind"]
                if kind in geometries or feature["geometry"]["type"] != "LineString":
                    raise ValueError("叠加文件存在重复图层或不支持的几何。")
                geometries[kind] = feature["geometry"]["coordinates"]
        gps, matched, projected = (geometries[k] for k in ("gps", "matched", "projected"))
        for line in (gps, matched, projected):
            if len(line) < 2 or any(len(c) != 2 or not all(math.isfinite(v) for v in c)
                                    or not -180 <= c[0] <= 180 or not -85 <= c[1] <= 85 for c in line):
                raise ValueError("叠加文件需要有效 WGS84 经度、纬度。")
        edges = [int(v) for v in record["opath"].split(",")]
        errors = [float(v) for v in record["error"].split(",")]
        path_edges = [int(v) for v in record["cpath"].split(",")]
        n = len(points)
        if not n == len(gps) == len(projected) == len(edges) == len(errors) == sample_info["points"]:
            raise ValueError("GPS、投影点、边 ID 或误差的点数不一致。")
        for p, coordinate in zip(points, gps):
            if str(p["vehicle_id"]) != str(sample_info["vehicle_id"]) or any(
                    abs(float(p[field])-value) > 1e-7 for field, value in zip(("lon", "lat"), coordinate)):
                raise ValueError("原始点与叠加数据不一致。")
            from datetime import datetime
            datetime.fromisoformat(p["time"].replace("Z", "+00:00"))
        from pyproj import Transformer
        xy = Transformer.from_crs(4326, metric_crs, always_xy=True)
        from shapely.geometry import LineString
        length = LineString(zip(*xy.transform(*zip(*matched)))).length
        actual_errors = []
        for a, b in zip(gps, projected):
            x, y = xy.transform(a[0], a[1])
            u, v = xy.transform(b[0], b[1])
            actual_errors.append(math.hypot(x-u, y-v))
        if any(not math.isfinite(e) or e < 0 or abs(e-actual) > .001 for e, actual in zip(errors, actual_errors)):
            raise ValueError("投影误差与叠加几何不一致。")
        metrics = summary["matching"]
        if abs(length-float(metrics["matched_geometry_length_m"])) > .01:
            raise ValueError("完整匹配路线长度与摘要不一致。")
        if edges != metrics["opath"] or path_edges != metrics["cpath"]:
            raise ValueError("匹配路径与摘要不一致。")
        union = gps + matched + projected
        source_hashes = inspection["input_sha256"]
        network_hash = summary.get('networkSha256')
        if not network_hash:
            candidates = [value for key,value in source_hashes.items() if Path(key).suffix.lower()=='.shp' and {'nodes','node'}.isdisjoint(Path(key).stem.split('_'))]
            network_hash = candidates[0] if len(candidates)==1 else None
        if not network_hash:
            raise ValueError("缺少原始路网来源标识。")
        return {"runId": path.name, "trajectoryId": trajectory_id, "vehicleId": sample_info["vehicle_id"],
                "crs": "EPSG:4326", "networkSha256": network_hash,
                "gpsCoordinates": gps, "matchedCoordinates": matched, "projectedCoordinates": projected,
                "timestamps": [p["time"] for p in points], "sourceLines": [int(p["source_line"]) for p in points],
                "pointEdgeIds": edges, "pathEdgeIds": path_edges, "errorsM": actual_errors,
                "bounds": [min(c[0] for c in union), min(c[1] for c in union),
                           max(c[0] for c in union), max(c[1] for c in union)],
                "summary": {"pointCount": n, "edgeCount": len(path_edges), "lengthM": length,
                            "meanErrorM": sum(actual_errors)/n, "maxErrorM": max(actual_errors),
                            "completionRatio": metrics["completion_ratio"], "durationS": sample_info["duration_s"]},
                "parameters": inspection["parameters"]}
