"""Local road network and saved map matching result browser."""
from __future__ import annotations

import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import socket
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser
from matching_data import MatchingStore

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
sys.path.insert(0,str(PROJECT/'fmm'))
from fmm.io import load_config, read_network
CATEGORIES = [
    {"id": "expressway", "label": "高速 / 快速路", "color": "#c46b39", "minZoom": 8},
    {"id": "arterial", "label": "主干道路", "color": "#bf964d", "minZoom": 8},
    {"id": "collector", "label": "次干道路", "color": "#889995", "minZoom": 11},
    {"id": "local", "label": "街巷道路", "color": "#aeb7b2", "minZoom": 13},
    {"id": "unknown", "label": "未分类道路", "color": "#aeb7b2", "minZoom": 8},
]


def category(highway: str) -> int:
    if highway in {"None", "unknown", "", "nan"}:
        return 4
    if highway in {"motorway", "motorway_link", "trunk", "trunk_link"}:
        return 0
    if highway in {"primary", "primary_link"}:
        return 1
    if highway in {"secondary", "secondary_link", "tertiary", "tertiary_link"}:
        return 2
    return 3


class RoadStore:
    def __init__(self, path: Path, *, network_options=None, viewer_options=None):
        self.path = path
        self.network_options = network_options or {}
        self.viewer_options = viewer_options or {}
        self.state = "loading"
        self.message = "正在读取路网并建立空间索引…"
        self.cache = OrderedDict()
        self.lock = threading.Lock()
        # A single query worker avoids allocating several large JSON results together.
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="road-query")

    def load(self):
        try:
            import numpy as np
            from shapely.geometry import box

            started = time.monotonic()
            network = read_network(self.path, **self.network_options)
            frame, _ = network.to_gdf()
            source_crs = network.diagnostics['input_crs']
            bounds_wgs84 = frame.to_crs(4326).total_bounds.tolist()
            self.message = "正在转换显示坐标并建立空间索引…"
            frame = frame.to_crs(3857)
            self.index = frame.sindex
            self.box = box
            self.bounds = frame.total_bounds.tolist()
            self.origin = [math.floor(self.bounds[0]), math.floor(self.bounds[1])]
            self.categories = np.array([category(str(h)) for h in frame.highway], dtype=np.uint8)
            # Relative coordinates reduce payload size; 0.01 m precision exceeds display needs.
            self.lines = [np.round(np.asarray(g.coords) - self.origin, 2).ravel().tolist()
                          for g in frame.geometry]
            node_count = len(network.nodes)
            self.meta = {
                "state": "ready", "bounds": self.bounds, "boundsWgs84": bounds_wgs84,
                "origin": self.origin, "edgeCount": len(frame), "nodeCount": node_count,
                "title": self.viewer_options.get("title", "Road network"),
                "places": self.viewer_options.get("places", []),
                "attribution": self.viewer_options.get("attribution", ""),
                "graphVersion": network.manifest.graph_version,
                "sourceSha256": network.manifest.graph_version,
                "sourceCrs": source_crs, "metricCrs": f"EPSG:{network.srid}", "displayCrs": "EPSG:3857", "categories": CATEGORIES,
                "sourceFile": self.path.name, "minZoom": 8, "maxZoom": 20,
            }
            with self.path.open("rb") as stream:
                self.meta["sourceFileSha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            self.state = "ready"
            print(f"Ready: {len(frame):,} edges, {time.monotonic() - started:.1f}s. Source unchanged.", flush=True)
        except Exception as error:
            self.message = f"路网加载失败：{error}"
            self.state = "error"
            print(self.message, flush=True)

    def status(self):
        return self.meta if self.state == "ready" else {"state": self.state, "message": self.message}

    def query(self, bbox, zoom):
        key = (tuple(bbox), int(zoom))
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
        indices = self.index.query(self.box(*bbox))
        eligible = [int(i) for i in indices if zoom >= CATEGORIES[int(self.categories[i])]['minZoom']]
        # Display-only importance quota; original algorithm inputs are untouched.
        selected=[]
        for category_id in range(len(CATEGORIES)):
            members=sorted(i for i in eligible if int(self.categories[i])==category_id)
            remaining=20000-len(selected)
            if remaining<=0:
                break
            if len(members)>remaining:
                members=[members[int(j*len(members)/remaining)] for j in range(remaining)]
            selected.extend(members)
        groups = [[] for _ in CATEGORIES]
        count = 0
        for index in selected:
            group = int(self.categories[index])
            if zoom >= CATEGORIES[group]["minZoom"]:
                groups[group].append(self.lines[index])
                count += 1
        value = {"bbox":bbox,"zoom":int(zoom),"count":count,"groups":groups,"origin":self.origin,
                 "display":{"viewportEdges":len(indices),"eligibleEdges":len(eligible),
                     "displayedEdges":count,"fullEdges":self.meta['edgeCount'],
                     "ratio":count/len(indices) if len(indices) else 1.,"limit":20000}}
        raw=json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        if len(raw)>8*1024**2:
            raise ValueError('当前视窗超出8MiB显示预算，请缩小范围。')
        result = gzip.compress(raw,compresslevel=3)
        with self.lock:
            self.cache[key] = result
            while len(self.cache) > 12:
                self.cache.popitem(last=False)
        return result


def encode(value):
    return gzip.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), compresslevel=3)


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        # Windows SO_REUSEADDR may silently share an occupied port with another app.
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    server_version = "RoadViewer/1.0"

    def send_bytes(self, payload, content_type, status=200, compressed=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def json(self, value, status=200):
        self.send_bytes(encode(value), "application/json; charset=utf-8", status, True)

    def do_GET(self):
        url = urlsplit(self.path)
        store = self.server.store
        if url.path == "/api/meta":
            return self.json(store.status())
        if url.path == "/api/matches":
            return self.json(self.server.matches.list_runs())
        if url.path.startswith("/api/matches/"):
            parts = url.path.split("/")
            if len(parts) != 5:
                return self.json({"error": "需要实验名称和轨迹 ID。"}, 400)
            try:
                if parts[4]=='trajectories':
                    params=parse_qs(url.query)
                    return self.json(self.server.matches.list_trajectories(parts[3],
                        page=int(params.get('page',['1'])[0]),page_size=int(params.get('page_size',['20'])[0]),
                        status=params.get('status',['all'])[0],region=params.get('region',['all'])[0],
                        road_type=params.get('road_type',['all'])[0],interval=params.get('interval',['all'])[0],
                        error_band=params.get('error_band',['all'])[0]))
                return self.json(self.server.matches.get(parts[3], parts[4]))
            except FileNotFoundError as error:
                return self.json({"error": str(error)}, 404)
            except (ValueError, KeyError, TypeError) as error:
                return self.json({"error": f"结果无法读取：{error}"}, 400)
            except OSError:
                return self.json({"error": "结果文件暂时无法读取，请重试。"}, 500)
        if url.path == "/api/roads":
            if store.state != "ready":
                return self.json(store.status(), 503)
            try:
                params = parse_qs(url.query)
                bbox = [float(v) for v in params["bbox"][0].split(",")]
                zoom = float(params["zoom"][0])
                if len(bbox) != 4 or not all(math.isfinite(v) for v in [*bbox, zoom]):
                    raise ValueError()
                if bbox[0] >= bbox[2] or bbox[1] >= bbox[3] or not 8 <= zoom <= 20:
                    raise ValueError()
                payload = store.worker.submit(store.query, bbox, zoom).result()
                return self.send_bytes(payload, "application/json; charset=utf-8", compressed=True)
            except (KeyError, ValueError):
                return self.json({"error": "需要有效 bbox=minX,minY,maxX,maxY 和 zoom=8..20。"}, 400)
            except Exception as error:
                print(f"Query failed: {error}", flush=True)
                return self.json({"error": "道路读取失败，请重试。"}, 500)
        allowed = {"/": ("index.html", "text/html; charset=utf-8"),
                   "/index.html": ("index.html", "text/html; charset=utf-8"),
                   "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                   "/map.js": ("map.js", "text/javascript; charset=utf-8"),
                   "/matching.js": ("matching.js", "text/javascript; charset=utf-8"),
                   "/extensions.js": ("extensions.js", "text/javascript; charset=utf-8")}
        if url.path not in allowed:
            return self.json({"error": "Not found"}, 404)
        name, mime = allowed[url.path]
        self.send_bytes((ROOT / name).read_bytes(), mime)

    def log_message(self, format, *args):
        if len(args) > 1 and str(args[1]) not in {"200", "304"}:
            super().log_message(format, *args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--edges", type=Path)
    parser.add_argument("--nodes", type=Path)
    parser.add_argument("--network-crs")
    parser.add_argument("--metric-crs")
    parser.add_argument("--title")
    parser.add_argument("--port", type=int, default=8879)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--results", type=Path)
    args = parser.parse_args()
    config = load_config(args.config) if args.config else {}
    section = config.get('network', {})
    edges = args.edges or section.get('edges')
    if not edges or not Path(edges).is_file():
        parser.error('Provide an existing road network with --edges or --config')
    options = dict(nodes=args.nodes or section.get('nodes'),
        metric_crs=args.metric_crs or config.get('metric_crs'),
        source_crs=args.network_crs or section.get('source_crs'),fields=section.get('fields'),
        node_fields=section.get('node_fields'),attributes=section.get('attributes'))
    viewer_options = dict(config.get('viewer', {}))
    if args.title: viewer_options['title'] = args.title
    if args.results:
        results = args.results
    elif config.get('output', {}).get('viewer'):
        results = Path(config['output']['viewer']).parent
    else:
        results = PROJECT/'results'
    store = RoadStore(Path(edges).resolve(),network_options=options,viewer_options=viewer_options)
    try:
        server = LocalServer(("127.0.0.1", args.port), Handler)
    except OSError as error:
        parser.error(f"Cannot bind port {args.port}: {error}. Try --port 8766.")
    server.store = store
    server.matches = MatchingStore(results)
    threading.Thread(target=store.load, daemon=True, name="road-loader").start()
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"Road viewer: {url}\nKeep this window open. Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
        store.worker.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    main()
