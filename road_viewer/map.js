import { EXTENSION_API_VERSION } from "./extensions.js";

const $ = (id) => document.getElementById(id);
const EARTH = 6378137;
const WORLD = 2 * Math.PI * EARTH;
const MIN_ZOOM = 8;
const MAX_ZOOM = 20;
const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
const toMercator = ([lon, lat]) => [EARTH * lon * Math.PI / 180,
  EARTH * Math.log(Math.tan(Math.PI / 4 + clamp(lat, -85, 85) * Math.PI / 360))];
const fromMercator = ([x, y]) => [x / EARTH * 180 / Math.PI,
  (2 * Math.atan(Math.exp(y / EARTH)) - Math.PI / 2) * 180 / Math.PI];

/** Local canvas map. Extension coordinates and fitBounds use WGS84. */
export class RoadMapViewer extends EventTarget {
  constructor(canvas, meta) {
    super();
    this.apiVersion = EXTENSION_API_VERSION;
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.meta = meta;
    this.center = [0, 0];
    this.zoom = 10;
    this.paths = [];
    this.visible = [true, true, true, true];
    this.layers = new Map();
    this.pointers = new Map();
    this.showLabels = true;
    this.ready = false;
    this.requestId = 0;
    this.resizeObserver = new ResizeObserver(() => {
      this.resize();
      if (this.ready) this.changed();
    });
    this.resizeObserver.observe(canvas);
    this.resize();
    this.bindInteractions();
    this.buildLayerControls();
    this.fitBounds(meta.boundsWgs84);
    this.ready = true;
  }

  get metersPerPixel() { return WORLD / (256 * 2 ** this.zoom); }
  resize() {
    this.width = this.canvas.clientWidth;
    this.height = this.canvas.clientHeight;
    this.dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.canvas.width = Math.round(this.width * this.dpr);
    this.canvas.height = Math.round(this.height * this.dpr);
    this.requestRender();
  }
  screenToWorld([x, y]) {
    return [this.center[0] + (x - this.width / 2) * this.metersPerPixel,
      this.center[1] - (y - this.height / 2) * this.metersPerPixel];
  }
  worldToScreen([x, y]) {
    return [(x - this.center[0]) / this.metersPerPixel + this.width / 2,
      (this.center[1] - y) / this.metersPerPixel + this.height / 2];
  }
  project(lonLat) { return this.worldToScreen(toMercator(lonLat)); }
  unproject(pixel) { return fromMercator(this.screenToWorld(pixel)); }
  getView() {
    return { center: fromMercator(this.center), zoom: this.zoom,
      bounds: [...this.unproject([0, this.height]), ...this.unproject([this.width, 0])] };
  }
  setView({ center, zoom = this.zoom }) {
    if (!Array.isArray(center) || center.length !== 2 || !center.every(Number.isFinite) || !Number.isFinite(zoom)) {
      throw new TypeError("setView requires finite WGS84 center and zoom.");
    }
    this.center = toMercator(center);
    this.zoom = clamp(zoom, MIN_ZOOM, MAX_ZOOM);
    this.changed();
  }
  fitBounds(bounds = this.meta.boundsWgs84, padding = {}) {
    if (!Array.isArray(bounds) || bounds.length !== 4 || !bounds.every(Number.isFinite) || bounds[0] > bounds[2] || bounds[1] > bounds[3]) {
      throw new TypeError("fitBounds requires [west, south, east, north] in WGS84.");
    }
    const lo = toMercator(bounds.slice(0, 2)), hi = toMercator(bounds.slice(2, 4));
    hi[0] = Math.max(hi[0], lo[0] + 1); hi[1] = Math.max(hi[1], lo[1] + 1);
    this.center = [(lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2];
    const left = padding.left ?? 55, right = padding.right ?? 55;
    const top = padding.top ?? 110, bottom = padding.bottom ?? 110;
    const resolution = Math.max((hi[0] - lo[0]) / Math.max(80, this.width - left - right),
      (hi[1] - lo[1]) / Math.max(80, this.height - top - bottom));
    this.zoom = clamp(Math.log2(WORLD / (256 * resolution)), MIN_ZOOM, MAX_ZOOM);
    this.center[0] -= (left - right) / 2 * this.metersPerPixel;
    this.center[1] += (top - bottom) / 2 * this.metersPerPixel;
    this.changed();
  }
  zoomAt(delta, pixel = [this.width / 2, this.height / 2]) {
    const world = this.screenToWorld(pixel);
    this.zoom = clamp(this.zoom + delta, MIN_ZOOM, MAX_ZOOM);
    this.center = [world[0] - (pixel[0] - this.width / 2) * this.metersPerPixel,
      world[1] + (pixel[1] - this.height / 2) * this.metersPerPixel];
    this.changed();
  }
  changed() {
    // Keep navigation near the loaded network bounds.
    const b = this.meta.bounds;
    this.center[0] = clamp(this.center[0], b[0] - 30000, b[2] + 30000);
    this.center[1] = clamp(this.center[1], b[1] - 30000, b[3] + 30000);
    this.requestRender();
    clearTimeout(this.fetchTimer);
    this.fetchTimer = setTimeout(() => this.fetchRoads(), 160);
    this.dispatchEvent(new CustomEvent("viewchange", { detail: this.getView() }));
  }
  requestRender() {
    if (this.frameId) return;
    this.frameId = requestAnimationFrame(() => { this.frameId = null; this.draw(); });
  }
  viewBox(margin = 0) {
    const lo = this.screenToWorld([-this.width * margin, this.height * (1 + margin)]);
    const hi = this.screenToWorld([this.width * (1 + margin), -this.height * margin]);
    return [...lo, ...hi];
  }
  async fetchRoads(force = false) {
    const view = this.viewBox(), zoom = Math.floor(this.zoom), old = this.coverage;
    if (!force && old && old.zoom === zoom && view[0] >= old.bbox[0] && view[1] >= old.bbox[1]
      && view[2] <= old.bbox[2] && view[3] <= old.bbox[3]) {
      // Invalidate any in-flight request for a now-obsolete view.
      this.controller?.abort();
      this.requestId++;
      this.updateStatus();
      return;
    }
    this.controller?.abort();
    this.controller = new AbortController();
    const requestId = ++this.requestId;
    const bbox = this.viewBox(.3).map(n => Math.round(n));
    $("status").textContent = "正在加载当前视野…";
    $("retry").hidden = true;
    try {
      const response = await fetch(`/api/roads?bbox=${bbox.join(",")}&zoom=${zoom}`, { signal: this.controller.signal });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (requestId !== this.requestId) return;
      this.paths = data.groups.map(lines => {
        const path = new Path2D();
        for (const line of lines) {
          path.moveTo(line[0], line[1]);
          for (let i = 2; i < line.length; i += 2) path.lineTo(line[i], line[i + 1]);
        }
        return { path, count: lines.length };
      });
      this.displaySummary = data.display;
      this.coverage = { bbox, zoom };
      this.updateStatus();
      this.requestRender();
    } catch (error) {
      if (error.name === "AbortError" || requestId !== this.requestId) return;
      $("status").textContent = "加载失败，请确认本地服务仍在运行";
      $("retry").hidden = false;
    }
  }
  updateStatus() {
    const visibleCount = this.paths.reduce((n, group, i) => n + (this.visible[i] && this.zoom >= this.meta.categories[i].minZoom ? group.count : 0), 0);
    $("status").textContent = !this.visible.some(Boolean) ? "道路图层已隐藏" :
      visibleCount ? `已加载 ${visibleCount.toLocaleString("zh-CN")} 条有向边 · 含视野周边` : "当前视野暂无所选道路，试试返回路网范围";
    if (this.meta.offlinePackage) $("status").textContent += " · 局部包，包外无背景";
    $("retry").hidden = true;
  }

  draw() {
    const ctx = this.ctx, dpr = this.dpr, resolution = this.metersPerPixel;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#f3f4ef";
    ctx.fillRect(0, 0, this.width, this.height);
    // Draw paths in local Mercator coordinates. Reuse Path2D when panning/zooming.
    ctx.save();
    ctx.translate(this.width / 2, this.height / 2);
    ctx.scale(1 / resolution, -1 / resolution);
    ctx.translate(this.meta.origin[0] - this.center[0], this.meta.origin[1] - this.center[1]);
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    for (let i = 3; i >= 0; i--) {
      if (!this.paths[i] || !this.visible[i] || this.zoom < this.meta.categories[i].minZoom) continue;
      const widths = this.zoom < 13 ? [1.4, 1.0, .65, .6] : [2.8, 2.0, 1.35, 1.0];
      ctx.lineWidth = widths[i] * resolution;
      ctx.strokeStyle = this.meta.categories[i].color;
      ctx.stroke(this.paths[i].path);
    }
    ctx.restore();
    if (this.showLabels && this.zoom < 15) this.drawLabels(ctx);
    const frame = { context: ctx, width: this.width, height: this.height, zoom: this.zoom,
      project: coordinate => this.project(coordinate), unproject: point => this.unproject(point) };
    for (const layer of [...this.layers.values()].sort((a, b) => (a.zIndex || 0) - (b.zIndex || 0))) {
      if (layer.visible === false) continue;
      ctx.save();
      try { layer.draw(frame); }
      catch (error) {
        layer.visible = false;
        console.error(`Layer ${layer.id} disabled:`, error);
        this.dispatchEvent(new CustomEvent("layererror", { detail: { id: layer.id, error } }));
      } finally { ctx.restore(); }
    }
    this.updateChrome();
  }
  drawLabels(ctx) {
    ctx.font = '600 13px "Microsoft YaHei", sans-serif';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.lineWidth = 5;
    ctx.lineJoin = "round";
    ctx.strokeStyle = "#f3f4ef";
    ctx.fillStyle = "#536b5e";
    const positions = [];
    for (const {name, longitude: lon, latitude: lat} of (this.meta.places || [])) {
      const [x, y] = this.project([lon, lat]);
      if (x < 20 || x > this.width - 20 || y < 20 || y > this.height - 70) continue;
      if (positions.some(p => Math.abs(p[0] - x) < 55 && Math.abs(p[1] - y) < 24)) continue;
      positions.push([x, y]);
      ctx.strokeText(name, x, y); ctx.fillText(name, x, y);
    }
  }
  updateChrome() {
    $("zoom-level").textContent = `缩放 ${this.zoom.toFixed(1)}`;
    $("zoom-in").disabled = this.zoom >= MAX_ZOOM;
    $("zoom-out").disabled = this.zoom <= MIN_ZOOM;
    const latitude = fromMercator(this.center)[1] * Math.PI / 180;
    const meters = this.metersPerPixel * Math.cos(latitude);
    const desired = meters * 100;
    const power = 10 ** Math.floor(Math.log10(desired));
    const distance = [5, 2, 1].find(n => n * power <= desired) * power;
    $("scale-line").style.width = `${distance / meters}px`;
    $("scale-text").textContent = distance >= 1000 ? `${distance / 1000} km` : `${distance} m`;
    $("detail-note").textContent = this.zoom < 11 ? "路网概览 · 放大至 11 级显示次干道" :
      this.zoom < 13 ? "区域视图 · 放大至 13 级显示街巷" : "街道视图 · 已显示全部道路级别";
    if (this.meta.offlinePackage) {
      $("display-caption").textContent = "局部离线包 · 包外无背景";
      $("display-caption").title = `包内 ${this.meta.packagedEdges} 条显示边；原始路网 ${this.meta.edgeCount} 边。`;
      $("detail-note").textContent += `。本HTML仅含${this.meta.packagedEdges.toLocaleString("zh-CN")}条背景显示边，包外无背景；不改变完整算法图。`;
    } else if (this.displaySummary) {
      const d = this.displaySummary;
      $("display-caption").textContent = `分级/限量显示 · 视窗 ${(d.ratio*100).toFixed(1)}%`;
      $("display-caption").title = `视窗（含缓冲）${d.displayedEdges}/${d.viewportEdges} 条边；只影响显示，算法图保持完整。`;
      $("detail-note").textContent += `。路网分级/限量显示：视窗 ${d.displayedEdges.toLocaleString("zh-CN")}/${d.viewportEdges.toLocaleString("zh-CN")} 边（${(d.ratio*100).toFixed(1)}%），单次上限20,000边；仅影响显示。`;
    }
    for (let i = 0; i < this.meta.categories.length; i++) {
      $(`lod-${i}`).hidden = this.zoom >= this.meta.categories[i].minZoom;
    }
  }
  buildLayerControls() {
    $("roads-visible").onchange = event => {
      for (const input of document.querySelectorAll("[data-road-category]")) {
        input.checked = event.target.checked;
        this.visible[Number(input.dataset.roadCategory)] = input.checked;
      }
      this.requestRender(); this.updateStatus();
    };
    this.meta.categories.forEach((item, i) => {
      const label = document.createElement("label"); label.className = "layer-row";
      const input = document.createElement("input"); input.type = "checkbox"; input.checked = true;
      input.dataset.roadCategory = String(i);
      input.addEventListener("change", () => {
        this.visible[i] = input.checked;
        $("roads-visible").checked = this.visible.some(Boolean);
        $("roads-visible").indeterminate = this.visible.some(Boolean) && !this.visible.every(Boolean);
        this.requestRender(); this.updateStatus();
      });
      const swatch = document.createElement("span"); swatch.className = "swatch";
      swatch.style.setProperty("--road-color", item.color);
      const title = document.createElement("span"); title.textContent = item.label;
      const badge = document.createElement("span"); badge.id = `lod-${i}`; badge.className = "lod-badge";
      badge.textContent = `${item.minZoom}+`;
      label.append(input, swatch, title, badge); $("road-layers").append(label);
    });
  }
  bindInteractions() {
    const canvas = this.canvas;
    const position = event => { const r = canvas.getBoundingClientRect(); return [event.clientX - r.left, event.clientY - r.top]; };
    const centroid = points => points.reduce((a, p) => [a[0] + p[0] / points.length, a[1] + p[1] / points.length], [0, 0]);
    const distance = points => Math.hypot(points[0][0] - points[1][0], points[0][1] - points[1][1]);
    canvas.addEventListener("pointerdown", event => {
      if (event.button !== 0) return;
      canvas.focus({ preventScroll: true });
      canvas.setPointerCapture(event.pointerId);
      this.pointers.set(event.pointerId, position(event));
      canvas.classList.add("dragging");
    });
    canvas.addEventListener("pointermove", event => {
      const pixel = position(event);
      const [lon, lat] = this.unproject(pixel);
      $("coordinates").textContent = `${lon.toFixed(5)}° E  ${lat.toFixed(5)}° N`;
      if (!this.pointers.has(event.pointerId)) return;
      const before = [...this.pointers.values()];
      this.pointers.set(event.pointerId, pixel);
      const after = [...this.pointers.values()];
      const anchor = this.screenToWorld(centroid(before)), next = centroid(after);
      if (before.length === 2) this.zoom = clamp(this.zoom + Math.log2(Math.max(distance(after), 1) / Math.max(distance(before), 1)), MIN_ZOOM, MAX_ZOOM);
      this.center = [anchor[0] - (next[0] - this.width / 2) * this.metersPerPixel,
        anchor[1] + (next[1] - this.height / 2) * this.metersPerPixel];
      this.changed();
    });
    const release = event => {
      this.pointers.delete(event.pointerId);
      if (!this.pointers.size) canvas.classList.remove("dragging");
    };
    canvas.addEventListener("pointerup", release);
    canvas.addEventListener("pointercancel", release);
    canvas.addEventListener("lostpointercapture", release);
    canvas.addEventListener("wheel", event => {
      event.preventDefault();
      const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? this.height : 1);
      this.zoomAt(clamp(-delta * .003, -1, 1), position(event));
    }, { passive: false });
    canvas.addEventListener("dblclick", event => { event.preventDefault(); this.zoomAt(event.shiftKey ? -1 : 1, position(event)); });
    canvas.addEventListener("keydown", event => {
      if (["+", "=", "-", "_", "Home", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) event.preventDefault();
      else return;
      if (["+", "="].includes(event.key)) return this.zoomAt(1);
      if (["-", "_"].includes(event.key)) return this.zoomAt(-1);
      if (event.key === "Home") return this.fitBounds();
      const step = this.metersPerPixel * (event.shiftKey ? 240 : 80);
      if (event.key === "ArrowLeft") this.center[0] -= step;
      if (event.key === "ArrowRight") this.center[0] += step;
      if (event.key === "ArrowUp") this.center[1] += step;
      if (event.key === "ArrowDown") this.center[1] -= step;
      this.changed();
    });
  }

  /** @param {import('./extensions.js').MapLayer} layer */
  addLayer(layer) {
    if (!layer || typeof layer.id !== "string" || !layer.id || typeof layer.draw !== "function") throw new TypeError("Layer requires id and draw(frame).");
    if (this.layers.has(layer.id)) throw new Error(`Layer already exists: ${layer.id}`);
    this.layers.set(layer.id, layer);
    this.requestRender();
    return layer;
  }
  removeLayer(id) {
    const layer = this.layers.get(id);
    if (!layer) return false;
    this.layers.delete(id);
    layer.onRemove?.();
    this.requestRender();
    return true;
  }
  setLayerVisibility(id, visible) {
    const layer = this.layers.get(id);
    if (!layer) throw new Error(`Unknown layer: ${id}`);
    layer.visible = Boolean(visible);
    this.requestRender();
  }
}

async function start() {
  try {
    const response = await fetch("/api/meta", { signal: AbortSignal.timeout(15000) });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const meta = await response.json();
    if (meta.state === "loading") {
      $("welcome-text").textContent = meta.message;
      setTimeout(start, 1000);
      return;
    }
    if (meta.state === "error") throw new Error(meta.message);
    $("network-title").textContent = meta.title || "路网浏览器";
    document.title = `${meta.title || "路网"} · 离线浏览器`;
    $("attribution").textContent = meta.attribution || "";
    window.roadViewer = new RoadMapViewer($("map"), meta);
    $("welcome").hidden = true;
    const count = meta.edgeCount.toLocaleString("zh-CN");
    $("dataset-summary").textContent = meta.offlinePackage ? `局部离线包 ${meta.packagedEdges.toLocaleString("zh-CN")} 边 · 原始路网 ${count} 边` : `${count} 条有向边 · ${meta.sourceCrs} 源数据`;
    if (meta.offlinePackage) {
      $("display-caption").textContent = "局部离线包 · 包外无背景";
      $("fit").title = "返回包内范围 (Home)";
      $("fit").setAttribute("aria-label", "返回包内范围");
    }
    $("zoom-in").onclick = () => window.roadViewer.zoomAt(1);
    $("zoom-out").onclick = () => window.roadViewer.zoomAt(-1);
    $("fit").onclick = () => window.roadViewer.fitBounds();
    $("retry").onclick = () => window.roadViewer.fetchRoads(true);
    $("place-labels").onchange = event => { window.roadViewer.showLabels = event.target.checked; window.roadViewer.requestRender(); };
    window.dispatchEvent(new CustomEvent("roadviewerready", { detail: window.roadViewer }));
  } catch (error) {
    $("welcome-title").textContent = "暂时无法打开路网";
    $("welcome-text").textContent = `${error.message}。请查看启动窗口的提示，修复后重新连接。`;
    document.querySelector(".spinner").hidden = true;
    $("reload").hidden = false;
    $("reload").onclick = () => location.reload();
  }
}
$("layers-toggle").onclick = () => {
  const expanded = $("layers-toggle").getAttribute("aria-expanded") === "true";
  $("layers-toggle").setAttribute("aria-expanded", String(!expanded));
  $("layer-content").hidden = expanded;
};
if (window.matchMedia("(max-width: 640px)").matches) $("layers-toggle").click();
$("fullscreen").onclick = async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await $("map-shell").requestFullscreen();
  } catch { $("status").textContent = "此浏览器不支持全屏，可以使用浏览器的 F11 键"; }
};
document.addEventListener("fullscreenchange", () => {
  const label = document.fullscreenElement ? "退出全屏" : "全屏";
  $("fullscreen").setAttribute("aria-label", label); $("fullscreen").title = label;
});
start();
import "./matching.js";
