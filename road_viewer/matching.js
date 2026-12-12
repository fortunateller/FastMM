/** Read-only FMM comparison layers. Geometry enters the viewer as WGS84. */
const $ = id => document.getElementById(id);
const COLORS = { gps: "#2767a9", route: "#754599", projected: "#34544b", error: "#627a88" };

class MatchingController {
  constructor(viewer) {
    this.viewer = viewer;
    this.selected = 0;
    this.visible = { gps: true, route: true, projected: true, errors: false };
    this.serial = 0;
    this.pageSerial = 0;
    this.page = 1;
    this.edgeColors = true;
    this.showDiagnostics = true;
    for (const [kind, zIndex] of [["route", 10], ["errors", 20], ["projected", 30], ["gps", 40]]) {
      viewer.addLayer({ id: `match-${kind}`, zIndex, draw: frame => {
        if (this.data) this.draw(kind, frame);
      } });
    }
    $("match-select").onchange = () => this.loadSelected();
    $("trajectory-status").onchange = () => this.loadPage(1);
    $("trajectory-select").onchange = () => this.loadTrajectory($("trajectory-select").value);
    $("batch-prev").onclick = () => this.loadPage(this.page-1);
    $("batch-next").onclick = () => this.loadPage(this.page+1);
    for (const id of ["case-region", "case-road", "case-interval", "case-error"]) $(id).onchange = () => this.loadPage(1);
    $("edge-colors").onchange = event => { this.edgeColors = event.target.checked; viewer.requestRender(); };
    $("diagnostics-visible").onchange = event => { this.showDiagnostics = event.target.checked; viewer.requestRender(); };
    $("edge-select").onchange = event => { if (event.target.value) this.inspectEdge(Number(event.target.value)); };
    $("edge-close").onclick = () => { $("edge-inspector").hidden = true; };
    window.addEventListener("keydown", event => { if (event.key === "Escape") $("edge-inspector").hidden = true; });
    $("match-retry").onclick = () => this.loadRuns();
    $("match-fit").onclick = () => this.fit();
    $("point-prev").onclick = () => this.selectPoint(this.selected - 1);
    $("point-next").onclick = () => this.selectPoint(this.selected + 1);
    $("point-select").onchange = event => this.selectPoint(Number(event.target.value));
    for (const input of document.querySelectorAll("[data-match-layer]")) {
      input.onchange = () => { this.visible[input.dataset.matchLayer] = input.checked; viewer.requestRender(); };
    }
    viewer.addEventListener("layererror", event => {
      if (event.detail.id.startsWith("match-")) this.message("叠加图层绘制失败，请重新读取结果。", true);
    });
    this.bindPicking();
    this.loadRuns();
  }
  message(text, error = false) {
    $("match-message").textContent = text;
    $("match-message").hidden = !text;
    $("match-message").classList.toggle("is-error", error);
    $("match-retry").hidden = !error;
  }
  async json(url, signal) {
    const response = await fetch(url, { signal });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `读取失败（${response.status}）`);
    return data;
  }
  async loadRuns() {
    this.listAbort?.abort();
    this.abort?.abort();
    this.pageAbort?.abort();
    this.pageSerial++;
    this.serial++;
    this.listAbort = new AbortController();
    const controller = this.listAbort;
    this.clear();
    $("match-select").disabled = true;
    this.message("正在读取实验记录…");
    try {
      const { runs } = await this.json("/api/matches", controller.signal);
      if (controller !== this.listAbort) return;
      this.runs = runs;
      $("match-select").replaceChildren();
      for (const run of runs) {
        const option = document.createElement("option");
        option.value = run.runId;
        const reproduction = run.runId.endsWith("_repro");
        option.textContent = run.state === "ready" ? (run.batch ? `${run.title} · ${run.trajectoryCount} 段` : `${reproduction ? "复现" : "样例"} · 车辆 ${run.vehicleId} · ${run.pointCount} 点`) : `${run.runId} · 无法读取`;
        option.title = run.runId;
        option.disabled = run.state !== "ready";
        $("match-select").append(option);
      }
      const ready = runs.find(run => run.state === "ready");
      if (!ready) {
        const option = document.createElement("option");
        option.textContent = "暂无可用匹配结果";
        $("match-select").prepend(option);
        $("match-select").selectedIndex = 0;
        this.message(runs.length ? "实验结果缺失或格式不完整，请检查结果目录后重新读取。" : "暂无匹配结果。完成一次样例匹配后，可重新读取。", true);
        return;
      }
      $("match-select").disabled = false;
      $("match-select").value = ready.runId;
      await this.loadSelected();
    } catch (error) {
      if (error.name !== "AbortError" && controller === this.listAbort) this.message(error.message, true);
    }
  }
  clear() {
    this.data = null;
    $("match-details").hidden = true;
    $("match-outcome").hidden = true;
    $("edge-inspector").hidden = true;
    $("color-tools").hidden = true;
    $("diagnostic-control").hidden = true;
    this.viewer.requestRender();
  }
  async loadSelected() {
    this.pageAbort?.abort();
    this.pageSerial++;
    const run = this.runs.find(item => item.runId === $("match-select").value);
    $("trajectory-controls").hidden = !run?.batch;
    if (!run || run.state !== "ready") return;
    if (run.batch) {
      $("trajectory-status").value = "all";
      for (const id of ["case-region", "case-road", "case-interval", "case-error"]) $(id).value = "all";
      return this.loadPage(1);
    }
    return this.loadTrajectory(run.trajectoryId);
  }
  async loadPage(page) {
    this.pageAbort?.abort();
    this.abort?.abort();
    this.serial++;
    const serial = ++this.pageSerial;
    this.pageAbort = new AbortController();
    const run = this.runs.find(item => item.runId === $("match-select").value);
    if (!run?.batch) return;
    this.clear();
    for (const id of ["trajectory-select", "batch-prev", "batch-next"]) $(id).disabled = true;
    this.message("正在读取轨迹列表…");
    try {
      const status = $("trajectory-status").value;
      const query = new URLSearchParams({page:String(page),page_size:"20",status,
        region:$("case-region").value,road_type:$("case-road").value,
        interval:$("case-interval").value,error_band:$("case-error").value});
      const listing = await this.json(`/api/matches/${encodeURIComponent(run.runId)}/trajectories?${query}`, this.pageAbort.signal);
      if (serial !== this.pageSerial) return;
      this.page = listing.page;
      $("batch-page").textContent = `${listing.page} / ${listing.totalPages} 页 · ${listing.total} 段`;
      $("batch-prev").disabled = listing.page <= 1;
      $("batch-next").disabled = listing.page >= listing.totalPages;
      $("batch-scope").textContent = "受控选段，每页20段；每次仅加载所选轨迹。";
      $("batch-scope").title = listing.scope;
      $("case-filters").hidden = !listing.filterOptions;
      if (listing.filterOptions) {
        const labels = {fast:"≤10 秒", regular:"10–60 秒", sparse:">60 秒", low:"≤20 m",medium:"20–50 m",high:">50 m",unknown:"未知/未完成"};
        for (const [id,field] of [["case-region","region"],["case-road","roadType"],["case-interval","intervalBand"],["case-error","errorBand"]]) {
          const selected = $(id).value;
          $(id).replaceChildren(new Option("全部", "all"));
          for (const value of listing.filterOptions[field]) $(id).append(new Option(labels[value] || value, value));
          $(id).value = [...$(id).options].some(option => option.value === selected) ? selected : "all";
        }
      }
      $("trajectory-select").replaceChildren();
      for (const item of listing.trajectories) {
        const option = document.createElement("option");
        option.value = item.trajectoryId;
        option.textContent = `${item.synthetic ? "SYNTHETIC · " : ""}${item.trajectoryId} · ${item.matched ? "成功" : "未完成"} · ${item.pointCount} 点`;
        option.title = `${item.dataset} · ${item.reason || "完整路径"}`;
        $("trajectory-select").append(option);
      }
      if (!listing.trajectories.length) {
        this.message("没有符合筛选条件的轨迹。可切换状态或实验记录。");
        return;
      }
      $("trajectory-select").disabled = false;
      await this.loadTrajectory(listing.trajectories[0].trajectoryId);
    } catch (error) {
      if (error.name !== "AbortError" && serial === this.pageSerial) this.message(error.message, true);
    }
  }
  async loadTrajectory(trajectoryId) {
    this.abort?.abort();
    this.abort = new AbortController();
    const serial = ++this.serial;
    const run = this.runs.find(item => item.runId === $("match-select").value);
    if (!run || run.state !== "ready") return;
    this.clear();
    this.message("正在加载匹配轨迹…");
    try {
      const data = await this.json(`/api/matches/${encodeURIComponent(run.runId)}/${encodeURIComponent(trajectoryId)}`, this.abort.signal);
      if (serial !== this.serial) return;
      if (![this.viewer.meta.sourceSha256, this.viewer.meta.sourceFileSha256].includes(data.networkSha256)) throw new Error("匹配结果与当前背景路网来源不一致。请加载生成这批结果时使用的路网。");
      this.data = data;
      document.querySelector(".matching").classList.toggle("is-colored",Boolean(data.coloring));
      $("color-tools").hidden = !data.pathSegments?.length;
      $("diagnostic-control").hidden = !data.candidateDiagnostics?.some(Boolean);
      $("graph-version-details").hidden = !data.graphVersion;
      $("graph-version").textContent = data.graphVersion || "";
      $("edge-select").replaceChildren(new Option("选择路段，或点击地图路径", ""));
      const edgeCounts = new Map();
      for (const row of data.pathSegments || []) edgeCounts.set(row.eid,(edgeCounts.get(row.eid)||0)+1);
      for (const [eid,count] of edgeCounts) $("edge-select").append(new Option(`${eid} · 出现 ${count} 次`,String(eid)));
      for (const kind of ["route", "errors", "projected", "gps"]) this.viewer.setLayerVisibility(`match-${kind}`, true);
      this.message("");
      $("match-details").hidden = false;
      $("match-caption").textContent = `${data.synthetic ? "SYNTHETIC 合成轨迹 · " : ""}车辆 ${data.vehicleId} · ${data.timestamps[0]?.slice(0, 10) || (data.timeKind === "relative" ? "相对时间" : "时间未提供")} · ${data.summary.edgeCount} 条路径边`;
      $("match-caption").title = data.runId;
      const matched = data.matched !== false;
      const reason = { no_candidates: "搜索半径内无候选道路", empty_candidates: "部分观测没有候选道路", gap_exceeds_delta: "选中连接超出预计算范围", no_feasible_path: "未找到可行候选链", path_recovery_failed: "完整道路路径恢复失败" }[data.reason] || data.reason;
      $("match-outcome").hidden = matched;
      $("match-outcome").dataset.state = matched ? "matched" : "failed";
      $("match-outcome").textContent = matched ? "" : `未完成匹配：${reason}。保留观测点与来源，不绘制匹配路径。${data.candidateDiagnostics?.some(Boolean) ? "空心菱形仅表示候选诊断。" : ""}`;
      $("match-outcome").title = data.reason || "";
      $("match-completion").textContent = `${data.summary.completedPointCount ?? data.summary.pointCount}/${data.summary.pointCount} 点完成`;
      $("match-length").textContent = data.summary.lengthM == null ? "—" : `${data.summary.lengthM.toLocaleString("zh-CN", { maximumFractionDigits: 3 })} m`;
      $("match-mean").textContent = data.summary.meanErrorM == null ? "—" : `${data.summary.meanErrorM.toFixed(3)} m`;
      $("match-max").textContent = data.summary.maxErrorM == null ? "—" : `${data.summary.maxErrorM.toFixed(3)} m`;
      $("point-select").replaceChildren();
      data.gpsCoordinates.forEach((_, index) => {
        const option = document.createElement("option"); option.value = index; option.textContent = `第 ${index + 1} 点`;
        $("point-select").append(option);
      });
      this.selectPoint(0);
      this.fit();
    } catch (error) {
      if (error.name !== "AbortError" && serial === this.serial) this.message(error.message, true);
    }
  }
  fit() {
    if (!this.data) return;
    const narrow = this.viewer.width <= 640;
    const panels = document.querySelector(".inspection-panels");
    this.viewer.fitBounds(this.data.bounds, narrow
      ? { left: 30, right: 85, top: 215, bottom: 135 }
      : { left: panels.offsetLeft + panels.offsetWidth + 45, right: 85, top: 115, bottom: 145 });
  }
  selectPoint(index) {
    if (!this.data) return;
    this.selected = Math.max(0, Math.min(index, this.data.gpsCoordinates.length - 1));
    const d = this.data, i = this.selected;
    $("point-count").textContent = `${i + 1} / ${d.gpsCoordinates.length}`;
    $("point-select").value = String(i);
    $("point-prev").disabled = i === 0;
    $("point-next").disabled = i === d.gpsCoordinates.length - 1;
    $("point-time").textContent = d.timestamps[i] || (d.elapsedSeconds?.[i] != null ? `起点后 ${d.elapsedSeconds[i]} 秒` : "未提供");
    $("point-time").title = d.timestamps[i] || "";
    const candidate = d.candidateDiagnostics?.[i];
    $("point-edge-label").textContent = candidate ? "候选边 ID" : "匹配边 ID";
    $("point-error-label").textContent = candidate ? "候选偏移" : "投影误差";
    $("point-edge").textContent = candidate ? String(candidate.eid) : (d.pointEdgeIds[i] == null ? "—" : String(d.pointEdgeIds[i]));
    $("point-error").textContent = candidate ? `${candidate.distanceM.toFixed(3)} m` : (d.errorsM[i] == null ? "—" : `${d.errorsM[i].toFixed(3)} m`);
    const source = d.sourceFiles?.[i] || "源文件";
    $("point-source").textContent = d.sourceLines[i] != null ? `${source} · 第 ${d.sourceLines[i]} 行` : d.sourceRecords?.[i] != null ? `${source} · 记录 ${d.sourceRecords[i]}，点 ${d.sourcePointIndices?.[i] ?? i}` : `${source} · 合成观测`;
    $("point-source").title = source;
    this.viewer.requestRender();
  }
  inspectEdge(eid) {
    const rows = this.data?.pathSegments?.filter(row => row.eid === eid) || [];
    if (!rows.length) return;
    const row=rows[0], indices=[...new Set(rows.flatMap(r=>r.pointIndices))].sort((a,b)=>a-b);
    $("edge-title").textContent = `路段 ${eid}`;
    $("edge-length").textContent = `${row.lengthM.toFixed(3)} m`;
    $("edge-traversed").textContent = `${rows.reduce((sum,r)=>sum+r.traversedLengthM,0).toFixed(3)} m`;
    $("edge-offset").textContent = row.meanOffsetM == null ? "无直接投影观测" : `${row.meanOffsetM.toFixed(3)} m`;
    $("edge-occurrences").textContent = rows.map(r=>r.pathIndex+1).join("、");
    $("edge-observations").textContent = indices.length ? indices.map(i=>i+1).join("、") : "连接边，无直接投影";
    $("edge-trajectories").textContent = row.trajectoryIds.join("、");
    $("edge-select").value = String(eid);
    $("edge-inspector").hidden = false;
  }
  pickEdge(target) {
    if (!this.visible.route || !this.data?.matched) return;
    let best=null;
    for (const row of this.data.pathSegments || []) {
      const points=row.coordinates.map(c=>this.viewer.project(c));
      for(let i=1;i<points.length;i++) {
        const a=points[i-1],b=points[i],dx=b[0]-a[0],dy=b[1]-a[1];
        const length=dx*dx+dy*dy;
        const t=length ? Math.max(0,Math.min(1,((target[0]-a[0])*dx+(target[1]-a[1])*dy)/length)) : 0;
        const distance=Math.hypot(target[0]-a[0]-t*dx,target[1]-a[1]-t*dy);
        if(distance<=7 && (!best || distance<best.distance)) best={eid:row.eid,distance};
      }
    }
    if(best)this.inspectEdge(best.eid);
  }
  bindPicking() {
    const canvas = this.viewer.canvas;
    const pixel = event => { const rect = canvas.getBoundingClientRect(); return [event.clientX - rect.left, event.clientY - rect.top]; };
    let down = null;
    canvas.addEventListener("pointerdown", event => {
      if (down) { down.cancelled = true; return; }
      if (event.button === 0) down = { id: event.pointerId, pixel: pixel(event), cancelled: false };
    });
    canvas.addEventListener("pointermove", event => {
      if (down && Math.hypot(...pixel(event).map((v, i) => v - down.pixel[i])) > 5) down.cancelled = true;
    });
    canvas.addEventListener("pointerup", event => {
      if (!down || event.pointerId !== down.id) return;
      const click = !down.cancelled; down = null;
      if (!click || !this.data) return;
      const target = pixel(event), hits = [];
      this.data.gpsCoordinates.forEach((c, i) => {
        const points = [];
        if (this.visible.gps) points.push(this.viewer.project(c));
        if (this.visible.projected && this.data.projectedCoordinates[i]) points.push(this.viewer.project(this.data.projectedCoordinates[i]));
        if (this.showDiagnostics && this.data.candidateDiagnostics?.[i]) points.push(this.viewer.project(this.data.candidateDiagnostics[i].coordinate));
        const distance = Math.min(...points.map(p => Math.hypot(p[0]-target[0], p[1]-target[1])));
        if (distance <= 11) hits.push({ i, distance });
      });
      if (!hits.length) { this.pickEdge(target); return; }
      hits.sort((a, b) => a.distance-b.distance || a.i-b.i);
      const overlapping = hits.filter(h => Math.abs(h.distance-hits[0].distance) < .5);
      const current = overlapping.findIndex(h => h.i === this.selected);
      this.selectPoint(overlapping[(current + 1) % overlapping.length].i);
    });
    canvas.addEventListener("pointercancel", () => { down = null; });
    canvas.addEventListener("lostpointercapture", () => { down = null; });
  }
  line(ctx, points, color, width, dash = []) {
    ctx.beginPath(); points.forEach((p, i) => i ? ctx.lineTo(...p) : ctx.moveTo(...p));
    ctx.strokeStyle = color; ctx.lineWidth = width; ctx.setLineDash(dash); ctx.stroke(); ctx.setLineDash([]);
  }
  draw(kind, { context: ctx, project }) {
    const d = this.data, selected = this.selected;
    ctx.lineJoin = "round"; ctx.lineCap = "round";
    if (kind === "route" && this.visible.route) {
      if (this.edgeColors && d.pathSegments?.length) {
        for (const row of d.pathSegments) this.line(ctx,row.coordinates.map(project),"#fffefa",6);
        for (const row of d.pathSegments) {
          const points=row.coordinates.map(project);
          this.line(ctx,points,row.color,3);
          for(let i=1;i<points.length;i++) {
            const a=points[i-1],b=points[i],length=Math.hypot(b[0]-a[0],b[1]-a[1]);
            if(length<25)continue;
            ctx.save();ctx.translate((a[0]+b[0])/2,(a[1]+b[1])/2);ctx.rotate(Math.atan2(b[1]-a[1],b[0]-a[0]));
            this.line(ctx,[[-4,-4],[1,0],[-4,4]],row.color,2);ctx.restore();
          }
        }
      } else {
      const points = d.matchedCoordinates.map(project);
      this.line(ctx, points, "#fffefa", 6);
      this.line(ctx, points, COLORS.route, 3);
      let spacing = 0;
      for (let i = 1; i < points.length; i++) {
        const a = points[i-1], b = points[i], length = Math.hypot(b[0]-a[0], b[1]-a[1]);
        if (length < .001) continue;
        let offset = 85 - spacing;
        for (; offset < length; offset += 85) {
          const x = a[0] + (b[0]-a[0])*offset/length, y = a[1] + (b[1]-a[1])*offset/length;
          ctx.save(); ctx.translate(x, y); ctx.rotate(Math.atan2(b[1]-a[1], b[0]-a[0]));
          this.line(ctx, [[-4,-4],[1,0],[-4,4]], COLORS.route, 2); ctx.restore();
        }
        spacing = (spacing + length) % 85;
      }
      }
    }
    if (kind === "errors") {
      if (this.visible.errors) d.gpsCoordinates.forEach((c, i) => { if (d.projectedCoordinates[i]) this.line(ctx, [project(c), project(d.projectedCoordinates[i])], COLORS.error, 1, [3,3]); });
      if (this.visible.gps && this.visible.projected && d.projectedCoordinates[selected]) this.line(ctx, [project(d.gpsCoordinates[selected]), project(d.projectedCoordinates[selected])], COLORS.error, 2);
    }
    if ((kind === "gps" || kind === "projected") && this.visible[kind]) {
      const points = (kind === "gps" ? d.gpsCoordinates : d.projectedCoordinates).map(c => c ? project(c) : null);
      const gpsColor=d.coloring ? "#F88825" : COLORS.gps;
      if (kind === "gps") this.line(ctx, points, d.coloring ? "#F88825" : "#5187b6", 1.5, [5,5]);
      const order = [...points.keys()].filter(i => i !== selected).concat(selected);
      for (const i of order) {
        if (!points[i]) continue;
        ctx.beginPath(); ctx.arc(...points[i], i === selected ? 6 : 3.5, 0, Math.PI*2);
        ctx.fillStyle = kind === "gps" ? gpsColor : "#fffefa"; ctx.fill();
        ctx.lineWidth = kind === "gps" ? 1.8 : 1.5;
        ctx.strokeStyle = kind === "gps" ? "#fffefa" : COLORS.projected; ctx.stroke();
      }
      if (kind === "gps") {
        const [x,y] = points[selected];
        ctx.font = '600 12px "Microsoft YaHei", sans-serif'; ctx.textAlign = "center";
        ctx.fillStyle = "#fffefa"; ctx.fillRect(x-13, y-29, 26, 18);
        ctx.fillStyle = gpsColor; ctx.fillText(String(selected+1), x, y-16);
      }
    }
    if(kind === "projected" && this.showDiagnostics) {
      for(const candidate of d.candidateDiagnostics || []) {
        if(!candidate)continue;
        const [x,y]=project(candidate.coordinate),r=candidate.pointIndex===selected?6:4;
        ctx.beginPath();ctx.moveTo(x,y-r);ctx.lineTo(x+r,y);ctx.lineTo(x,y+r);ctx.lineTo(x-r,y);ctx.closePath();
        ctx.fillStyle="#fffefa";ctx.fill();ctx.strokeStyle="#B65D10";ctx.lineWidth=1.5;ctx.stroke();
      }
    }
  }
}

$("matching-toggle").onclick = () => {
  const expanded = $("matching-toggle").getAttribute("aria-expanded") === "true";
  $("matching-toggle").setAttribute("aria-expanded", String(!expanded));
  $("matching-content").hidden = expanded;
};
if (window.matchMedia("(max-width: 640px)").matches) $("matching-toggle").click();
const start = viewer => { window.matchingViewer = new MatchingController(viewer); };
if (window.roadViewer) start(window.roadViewer);
else window.addEventListener("roadviewerready", event => start(event.detail), { once: true });
