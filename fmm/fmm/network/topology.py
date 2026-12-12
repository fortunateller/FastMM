"""Read-only topology diagnostics with explicit directed/physical conventions."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
import json
from pathlib import Path
import time

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components
import shapely

from ..errors import NetworkSchemaError
from .clean import clean_network
from .schema import Network, NetworkData


@dataclass(frozen=True)
class _TopologyData:
    network: NetworkData
    node_ids: tuple[int, ...]
    edge_ids: tuple[int, ...]
    xy: np.ndarray
    source: np.ndarray
    target: np.ndarray
    incoming: np.ndarray
    outgoing: np.ndarray
    total: np.ndarray
    neighbor_degree: np.ndarray
    weak_labels: np.ndarray
    strong_labels: np.ndarray
    dead_end_mask: np.ndarray

    def __post_init__(self):
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, np.ndarray): value.flags.writeable = False


@dataclass(frozen=True)
class TopologyReport:
    n_nodes: int
    n_edges: int
    n_weak_components: int
    largest_component_nodes: int
    largest_component_ratio: float
    n_strongly_connected_components: int
    largest_scc_ratio: float
    n_isolated_nodes: int
    n_dangling_nodes: int
    dangling_node_list: list[int]
    n_self_loops: int
    degree_stats: dict[str, float]
    n_dead_end_edges: int
    topology_ok: bool
    warnings: list[str]
    details: dict = field(default_factory=dict)
    _data: _TopologyData | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict:
        # Round-trip also detaches mutable lists/dicts; never expand per-node arrays.
        return json.loads(json.dumps({f.name: getattr(self, f.name) for f in fields(self) if not f.name.startswith("_")},
                                     ensure_ascii=False, allow_nan=False))


@dataclass(frozen=True)
class AuditReport:
    schema_version: str
    checks: list[dict]
    passed: bool
    evidence_paths: list[str]
    topology: TopologyReport

    def to_dict(self):
        return {"schema_version": self.schema_version, "checks": self.checks,
                "passed": self.passed, "evidence_paths": self.evidence_paths,
                "details": self.topology.to_dict()}


def _arrays(network):
    _, safety = clean_network(network)
    if not safety.details["routing_ready"]:
        raise NetworkSchemaError("拓扑分析拒绝未解决的几何/权重/端点问题；先核对清洗隔离报告")
    nodes = tuple(network.nodes)
    edges = tuple(network.edges)
    lookup = {nid: i for i, nid in enumerate(nodes)}
    source = np.fromiter((lookup[e.source] for e in network.edges.values()), dtype=np.int64, count=len(edges))
    target = np.fromiter((lookup[e.target] for e in network.edges.values()), dtype=np.int64, count=len(edges))
    incoming = np.bincount(target, minlength=len(nodes))
    outgoing = np.bincount(source, minlength=len(nodes))
    total = incoming + outgoing
    dead = ((total[source] == 1) & (total[target] > 1)) | ((total[target] == 1) & (total[source] > 1))
    return nodes, edges, source, target, incoming, outgoing, total, dead, safety


def _intersections(network: NetworkData, sample_limit=50) -> dict:
    records = list(network.edges.values())
    geometries = np.array([e.geometry for e in records], dtype=object)
    source = np.array([e.source for e in records], dtype=np.int64)
    target = np.array([e.target for e in records], dtype=np.int64)
    counts = {"interior_crossing": 0, "point_contact": 0, "linear_overlap": 0, "other": 0}
    examples = []
    tree = shapely.STRtree(geometries)
    # Each unordered pair is counted once, deterministic input-order sampling.
    for offset in range(0, len(records), 10000):
        pair = tree.query(geometries[offset:offset + 10000], predicate="intersects")
        a, b = pair[0] + offset, pair[1]
        distinct = ((a < b) & (source[a] != source[b]) & (source[a] != target[b]) &
                    (target[a] != source[b]) & (target[a] != target[b]))
        a, b = a[distinct], b[distinct]
        order = np.lexsort((b, a))
        a, b = a[order], b[order]
        intersection = shapely.intersection(geometries[a], geometries[b])
        crosses = shapely.crosses(geometries[a], geometries[b])
        types = shapely.get_type_id(intersection)
        linear = np.isin(types, [1, 5])
        point = np.isin(types, [0, 4]) & ~crosses
        categories = np.full(len(a), "other", dtype=object)
        categories[point] = "point_contact"
        categories[linear] = "linear_overlap"
        categories[crosses] = "interior_crossing"
        for name in counts: counts[name] += int((categories == name).sum())
        for i in range(min(sample_limit - len(examples), len(a))):
            p = intersection[i].representative_point()
            examples.append({"eid_a": records[a[i]].eid, "eid_b": records[b[i]].eid,
                             "kind": str(categories[i]), "x": float(p.x), "y": float(p.y),
                             "status": "needs_review", "grade_separation": "unknown_no_layer_bridge_tunnel_fields"})
    return {"checked": True, "pair_count": sum(counts.values()), "categories": counts, "sample_limit": sample_limit,
            "sample": examples, "scope": "all_intersecting_unordered_pairs_without_shared_endpoint_ids; no_near_miss_or_shared_id_extra_crossings",
            "interpretation": "二维相交不能区分立交与漏连；缺层级证据，禁止自动连接/打断", "modified": False}


def analyze_topology(network: NetworkData, *, sample_dangling: int = 50) -> TopologyReport:
    """只读诊断弱/强分量、度数、悬挂及未连二维相交，不修改路网。"""
    if not isinstance(sample_dangling, int) or isinstance(sample_dangling, bool) or sample_dangling < 0:
        raise ValueError("sample_dangling必须是非负整数")
    started = time.perf_counter()
    node_ids, edge_ids, s, t, incoming, outgoing, total, dead, safety = _arrays(network)
    n, m = len(node_ids), len(edge_ids)
    # Parallel multiplicities belong to degrees; connectivity only needs presence.
    adjacency = csr_matrix((np.ones(m, dtype=np.int32), (s, t)), shape=(n, n))
    nw, weak = connected_components(adjacency, directed=True, connection="weak")
    ns, strong = connected_components(adjacency, directed=True, connection="strong")
    weak_sizes = np.bincount(weak, minlength=nw)
    strong_sizes = np.bincount(strong, minlength=ns)
    largest = int(weak_sizes.max()) if n else 0
    largest_scc = int(strong_sizes.max()) if n else 0
    ratio = largest / n if n else 0.
    scc_ratio = largest_scc / n if n else 0.
    # Unique unordered neighbor pairs; self-loops do not create a physical exit.
    neighbors = np.column_stack((np.minimum(s, t), np.maximum(s, t)))
    neighbors = np.unique(neighbors[s != t], axis=0)
    neighbor_degree = np.bincount(neighbors.reshape(-1), minlength=n)
    physical = neighbor_degree == 1
    physical_edge = ((neighbor_degree[s] == 1) & (neighbor_degree[t] > 1)) | ((neighbor_degree[t] == 1) & (neighbor_degree[s] > 1))
    dangling_indices = np.flatnonzero(total == 1)
    isolated = int((total == 0).sum())
    loops = int((s == t).sum())
    xy = np.array([(node.x, node.y) for node in network.nodes.values()], dtype=np.float64).reshape(-1, 2)
    stats = {}
    for prefix, values in (("in", incoming), ("out", outgoing), ("total", total)):
        for key, val in (("min", values.min() if n else 0), ("median", np.median(values) if n else 0),
                         ("mean", values.mean() if n else 0), ("max", values.max() if n else 0),
                         ("p99", np.percentile(values, 99) if n else 0)):
            stats[f"{prefix}_{key}"] = float(val)
    lengths = np.fromiter((e.length_m for e in network.edges.values()), dtype=np.float64, count=m)
    total_length = float(lengths.sum())
    dead_length = float(lengths[dead].sum())
    high = np.flatnonzero(total > 20)
    warning_list = []
    if not n: warning_list.append("空图，不能用于匹配")
    if n and ratio < .95: warning_list.append("路网碎片化，可能影响匹配")
    if nw > 1: warning_list.append(f"存在{nw}个弱分量；跨弱分量无法路由，全部保留")
    if ns > 1: warning_list.append(f"存在{ns}个强分量；弱连通不保证任意有向OD可达")
    if isolated: warning_list.append(f"孤立节点{isolated}个，仅标记不删除")
    if loops: warning_list.append(f"自环边{loops}条，需核对；清洗默认保留自环，不能自动断言清洗失败")
    if len(high): warning_list.append(f"总度>20的节点{len(high)}个，需人工核对")
    crossing_start = time.perf_counter()
    crossings = _intersections(network)
    crossing_seconds = time.perf_counter() - crossing_start
    if crossings["pair_count"]:
        warning_list.append(f"{crossings['pair_count']}对不共享节点ID的边发生二维相交；可能立交或漏连，缺层级证据，不修改")
    graph_version = network.manifest.graph_version if network.manifest else None
    details = {
        "definitions": {
            "in_degree": "d_in(v)=sum_e 1[target(e)=v]，含有向平行重数，自环入度+1",
            "out_degree": "d_out(v)=sum_e 1[source(e)=v]；mean_out=E/V，自环出度+1",
            "total_degree": "d(v)=d_in(v)+d_out(v)，自环总度+2",
            "weak_components": "忽略有向性的可达等价类；largest_weak_ratio=max|C_w|/V",
            "strong_components": "双向均可达的等价类；largest_scc_ratio=max|C_s|/V",
            "isolated": "d(v)=0", "dangling_node": "d(v)=1；此口径不包含所有双向断头路",
            "dangling_edge": "(d(s)=1 and d(t)>1) or (d(t)=1 and d(s)>1)",
            "physical_terminal": "无向简单图中独立邻居数=1，忽略方向/平行重数/自邻接",
            "dangling_length_ratio": "sum(length(e) for dangling e)/sum(length(e) for all directed e)",
            "topology_ok": "V>0、无自环、无孤立且最大弱分量>=95%；仅基础诊断阈值，不是精度/全OD可达证明",
        },
        "graph_version": graph_version, "modified": False,
        "sample_policy": "input_node_order_first_N", "sample_dangling": sample_dangling,
        "dangling_nodes_sample": [{"nid": node_ids[i], "x": float(xy[i, 0]), "y": float(xy[i, 1])} for i in dangling_indices[:sample_dangling]],
        "dead_end_edge_ids": [edge_ids[i] for i in np.flatnonzero(dead)],
        "dead_end_length_m": dead_length, "dead_end_length_fraction": dead_length / total_length if total_length else 0.,
        "total_directed_length_m": total_length,
        "physical_terminal_nodes": int(physical.sum()), "physical_terminal_directed_edges": int(physical_edge.sum()),
        "physical_terminal_length_m": float(lengths[physical_edge].sum()),
        "physical_terminal_sample": [{"nid": node_ids[i], "x": float(xy[i, 0]), "y": float(xy[i, 1]), "directed_total_degree": int(total[i])}
                                     for i in np.flatnonzero(physical)[:sample_dangling]],
        "directed_sources": int(((incoming == 0) & (outgoing > 0)).sum()),
        "directed_sinks": int(((outgoing == 0) & (incoming > 0)).sum()),
        "high_degree_nodes": [{"nid": node_ids[i], "degree": int(total[i]), "x": float(xy[i, 0]), "y": float(xy[i, 1])} for i in high],
        "weak_top10_sizes": sorted(map(int, weak_sizes), reverse=True)[:10],
        "strong_top10_sizes": sorted(map(int, strong_sizes), reverse=True)[:10],
        "largest_scc_nodes": largest_scc, "outside_largest_weak_nodes": n - largest,
        "outside_largest_scc_nodes": n - largest_scc,
        "intersection_diagnostics": crossings,
        "intersection_seconds": crossing_seconds, "analysis_seconds": time.perf_counter() - started,
        "component_backend": "scipy.sparse.csgraph; temporary_diagnostic_CSR_only; not_W7_graph_delivery",
        "clean_safety_passed": safety.details["routing_ready"],
        "parallel_diagnostics": {k: safety.details["detected"][k] for k in (
            "same_endpoint_groups", "same_endpoint_extra_edges", "parallel_groups", "exact_duplicate_groups", "same_geometry_attribute_conflict_groups")},
        "sparse_graph_check": {"edges_per_node": m / n if n else 0., "density_without_loops": int((s != t).sum()) / (n * (n-1)) if n > 1 else 0.,
                               "mean_in_equals_E_div_V": bool(np.isclose(stats["in_mean"], m / n if n else 0.)),
                               "mean_out_equals_E_div_V": bool(np.isclose(stats["out_mean"], m / n if n else 0.))},
        "recommendation": "保留+标记；不删除悬挂边或小分量；候选/转移/反向移动机制另验，不自动降权",
    }
    data = _TopologyData(network, node_ids, edge_ids, xy, s, t, incoming, outgoing, total, neighbor_degree, weak, strong, dead)
    return TopologyReport(n, m, nw, largest, ratio, ns, scc_ratio, isolated, len(dangling_indices),
                          [node_ids[i] for i in dangling_indices[:sample_dangling]], loops, stats, int(dead.sum()),
                          bool(n and not loops and not isolated and ratio >= .95), warning_list, details, data)


def audit_topology(network: Network) -> AuditReport:
    """报告连通分量、悬挂/孤立节点、平行边、相交但未连接等，不删除。"""
    report = analyze_topology(network)
    checks = [{"name": "topology_thresholds", "passed": report.topology_ok},
              {"name": "mean_in_out_equals_E_div_V", "passed": all(report.details["sparse_graph_check"][k]
                for k in ("mean_in_equals_E_div_V", "mean_out_equals_E_div_V"))},
              {"name": "input_not_modified", "passed": not report.details["modified"]}]
    return AuditReport("1.0.0", checks, all(c["passed"] for c in checks), [], report)


def find_dangling_edges(network: NetworkData) -> list[int]:
    """按有向多重总度，一端等于1且另一端大于1，返回原eid。"""
    _, edge_ids, _, _, _, _, _, mask, _ = _arrays(network)
    return [edge_ids[i] for i in np.flatnonzero(mask)]


def plot_topology(network: NetworkData, report: TopologyReport, out_dir: str) -> list[str]:
    """在独占新目录输出3张300dpi中文PNG及字体/抽样/尺寸清单。"""
    data = report._data
    if data is None or data.network is not network:
        raise NetworkSchemaError("拓扑报告未绑定同一不可变NetworkData，拒绝绘图")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.text import Text
    from matplotlib import font_manager
    from matplotlib.collections import LineCollection
    from matplotlib.lines import Line2D
    from fontTools.ttLib import TTFont
    from PIL import Image
    from ..viz.style import font_setup
    font_path = Path(font_setup().get_file())
    font_manager.fontManager.addfont(str(font_path))
    font_name = font_manager.FontProperties(fname=str(font_path)).get_name()
    output = Path(out_dir).absolute()
    output.mkdir(parents=True, exist_ok=False)
    segments = [np.asarray(e.geometry.coords, dtype=np.float64) for e in network.edges.values()]
    font_texts = ["路网弱连通分量", "节点", "有向边", "最大分量", "其余分量各用一种颜色", "东向坐标（米）", "北向坐标（米）",
                  "有向多重图度数分布", "入度", "出度", "节点数（对数）", "度数", "中位数", "字体", "方向及平行重数均计入，自环入出各加一",
                  "悬挂节点诊断", "红点为总度等于一的节点", "显示", "全部路段保留，未删除小分量或断头路", "样本数"]
    cmap = TTFont(str(font_path), fontNumber=0).getBestCmap()
    if any(ord(ch) not in cmap for text in font_texts for ch in text if not ch.isspace()):
        raise RuntimeError("所选字体缺失图中文字字形")
    outputs, image_info = [], []
    def finish(fig, name, foot):
        fig.text(.5, .025, f"{foot}  |  字体：{font_name}", ha="center", fontsize=10)
        fig.tight_layout(rect=(0, .055, 1, .97))
        fig.canvas.draw()
        all_text = "".join(t.get_text() for t in fig.findobj(Text))
        if any(ord(ch) not in cmap for ch in all_text if not ch.isspace()):
            raise RuntimeError("实际图中文字存在缺失字形，拒绝交付")
        path = output / name
        fig.savefig(path, dpi=300, facecolor="white")
        plt.close(fig)
        with Image.open(path) as im:
            info = {"path": str(path), "width": im.width, "height": im.height, "dpi": list(im.info.get("dpi", ())), "font": font_name}
        if info["width"] < 1600 or info["height"] < 900 or any(abs(d - 300) > .1 for d in info["dpi"]):
            raise RuntimeError("PNG尺寸或dpi验收失败")
        outputs.append(str(path)); image_info.append(info)
    def base(ax):
        ax.set_xlabel("东向坐标（米）", fontsize=12); ax.set_ylabel("北向坐标（米）", fontsize=12)
        ax.set_aspect("equal"); ax.autoscale_view(); ax.ticklabel_format(style="plain", useOffset=False)
        ax.tick_params(labelsize=10)
    with plt.rc_context({"font.family": font_name, "axes.unicode_minus": False}):
        sizes = np.bincount(data.weak_labels, minlength=report.n_weak_components)
        rank = sorted(range(len(sizes)), key=lambda i: (-sizes[i], i))
        colors = np.zeros((len(rank), 4))
        for i, label in enumerate(rank):
            colors[label] = matplotlib.colors.to_rgba("#7898b0") if i == 0 else (*matplotlib.colors.hsv_to_rgb([(i * .61803398875) % 1, .8, .8]), 1.)
        fig, ax = plt.subplots(figsize=(12, 8))
        edge_labels = data.weak_labels[data.source]
        ax.add_collection(LineCollection(segments, colors=colors[edge_labels], linewidths=np.where(edge_labels == (rank[0] if rank else -1), .18, .5)))
        base(ax)
        ax.set_title(f"路网弱连通分量\n{report.n_nodes:,} 节点 / {report.n_edges:,} 有向边", fontsize=18)
        ax.legend(handles=[Line2D([0], [0], color="#7898b0", label=f"最大分量 {report.largest_component_ratio:.2%}"),
                           Line2D([0], [0], color="#b34934", label=f"其余 {max(0, report.n_weak_components-1)} 分量各用一种颜色")], loc="upper right", fontsize=11)
        finish(fig, "topology_components.png", "全部路段保留，未删除小分量或断头路")
        fig, axes = plt.subplots(1, 2, figsize=(12, 8))
        for ax, values, name, color in ((axes[0], data.incoming, "入度", "#377ba8"), (axes[1], data.outgoing, "出度", "#aa6544")):
            count = np.bincount(values)
            ax.bar(np.arange(len(count)), count, color=color, width=.8)
            median = float(np.median(values)) if len(values) else 0.
            ax.axvline(median, color="#bd3232", linestyle="--", linewidth=1.5, label=f"中位数 {median:g}")
            ax.set_yscale("log"); ax.set_xlabel("度数", fontsize=12); ax.set_ylabel("节点数（对数）", fontsize=12)
            ax.set_title(name, fontsize=16); ax.legend(fontsize=11); ax.grid(axis="y", alpha=.15)
        fig.suptitle(f"有向多重图度数分布：{report.n_nodes:,} 节点 / {report.n_edges:,} 边", fontsize=18)
        finish(fig, "topology_degree_hist.png", "方向及平行重数均计入，自环入出各加一")
        selected = np.flatnonzero(data.total == 1)
        if len(selected) > 200:
            selected = np.sort(np.random.default_rng(20261025).choice(selected, 200, replace=False))
        fig, ax = plt.subplots(figsize=(12, 8))
        ax.add_collection(LineCollection(segments, colors="#aab9c4", linewidths=.18))
        ax.scatter(data.xy[selected, 0], data.xy[selected, 1], color="#d42b2b", s=10, label=f"悬挂节点：显示{len(selected)} / 全部{report.n_dangling_nodes}", zorder=3)
        base(ax); ax.legend(loc="upper right", fontsize=11)
        ax.set_title(f"悬挂节点诊断\n{report.n_nodes:,} 节点 / {report.n_edges:,} 有向边", fontsize=18)
        finish(fig, "topology_dangling.png", "红点为总度等于一的节点；固定抽样，保留全部路段")
    manifest = {"images": image_info, "font_path": str(font_path), "font": font_name,
                "glyph_check_passed": True, "dangling_sample_seed": 20261025,
                "dangling_plotted_node_ids": [data.node_ids[i] for i in selected], "graph_version": report.details["graph_version"],
                "modified_network": False, "visual_review": "not_performed_by_plot_function"}
    (output / "figure_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return outputs
