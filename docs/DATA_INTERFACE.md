# Data Interface

本文定义 FastMM 的路网、观测轨迹、配置和匹配结果格式，供数据接入与应用开发使用。配置版本为 `schema_version: 1`，查看器使用 `viewer-batch-v1` 目录格式和 `apiVersion: 1` 载荷。

系统分层、模块关系和运行流程见 [Architecture](ARCHITECTURE.md)。

## 接口概览

`fmm.io` 将输入文件转换为 `NetworkData` 和 `Trajectory`，匹配接口返回 `MatchResult`。字段映射和坐标转换由文件读取器完成；算法使用统一米制投影中的有向路网和观测点。

| Python 入口 | 作用 |
|---|---|
| `load_config(path)` | 读取配置，按配置文件所在目录解析相对路径 |
| `read_network(edges, nodes=None, *, metric_crs=None, source_crs=None, fields=None, node_fields=None, attributes=None)` | 读取、映射、投影并校验路网 |
| `read_trajectories(path, *, source_crs, metric_crs, graph_version, fields=None, sample_interval_s=None, dataset='', synthetic=False, limit=None)` | 读取轨迹，返回 `list[Trajectory]` |
| `match_trajectory(gps_points, traj_id, *, network, index, strategy, sigma, ...)` | 输入为工作坐标系中的 `(N, 2)` 数组 |
| `to_viewer_v1(trajectory, result, network)` | 将结果转成 WGS84 查看器载荷 |
| `ViewerBatchWriter(path, network, *, title=..., parameters=None)` | `add(trajectory, result)` 逐条写结果，`finish()` 最后发布清单 |

## 坐标与单位

- 所有二维坐标的顺序都是 `x, y`；经纬度为 `longitude, latitude`。
- `source_crs` 描述输入文件中的真实坐标系。文件已有 CRS 时，显式配置必须与文件一致。
- `metric_crs` 是匹配使用的坐标系，必须是有 EPSG 编码、横向单位为米的投影。不得使用经纬度或英尺直接计算匹配距离。
- 使用配置文件时必须填写 `metric_crs`。直接使用 CLI 或 Python 时，可以沿用路网已有的米制 CRS；经纬度路网必须显式指定目标投影。
- 来源坐标系与目标投影须明确声明。GCJ-02、BD-09 数据需先转换为受支持的坐标系，不能直接声明为 `EPSG:4326`。
- 搜索半径 `r`、噪声参数 `sigma`、预计算距离 `delta` 和输出距离均以米计。
- 网页接收 WGS84 坐标，Canvas 使用 Web Mercator 显示。显示支持纬度 ±85° 内、没有跨越日期变更线的区域；米制测量使用 `metricCrs`。

## 路网文件

支持 Shapefile、GeoPackage、GeoJSON、GeoParquet，以及含 WKT 的 CSV/普通 Parquet 表。GeoPackage 默认读取首个图层；需要其他图层时先导出为单层文件。

### 有向边

| 标准字段 | 要求 |
|---|---|
| `id` | 唯一的 int64 道路 ID，可以不连续 |
| `source` | 起点 int64 ID |
| `target` | 终点 int64 ID |
| `geometry` | 有效、非空、二维 `LineString`；表格中可用 WKT |
| `name` | 可选名称 |
| `highway` | 可选道路类别；缺少时按未分类道路显示 |
| `oneway` | 可选原始属性，不触发补边或反转 |
| `osmid` | 可选来源 ID |
| `length` / `length_m` | 可选原始米长，用于诊断；算法使用投影后几何长度 |

每行必须是一条已经展开的有向边，几何方向为 `source → target`。双向道路应提供两条方向相反、ID 不同的边。不同道路即便有相同起终点，也必须保留各自 ID。

使用文本 WKT 时应保留足够坐标精度，避免导出舍入后与节点坐标不一致。

不接受空 ID、重复道路 ID、浮点 ID、零长度或非有限几何。节点 ID 和道路 ID 均须落在有符号 int64 范围内。网页中的道路 ID 还须满足 `abs(id) <= 2**53 - 1`，以免 JavaScript 丢失整数精度。

### 节点与属性

节点文件可省略。省略时，程序用有向边的起终点建立节点表；同一节点的端点坐标差异超过 0.01 米则报错。

提供节点文件时，需要 `id` 和 `Point geometry`，或 `id, x, y`。字段可通过 `node_fields` 映射；重投影后会同步更新 `x, y`。节点与边须声明相同来源坐标系，或者事先准备到同一坐标系。

可选 `attributes` 是同一边表的独立属性文件，要求 `id, source, target` 一一对应。它沿用边表字段映射；不需要独立属性表时省略该项。

### 字段映射

映射方向为“标准字段 → 输入列名”：

```json
{"id": "edge_id", "source": "from_node", "target": "to_node", "geometry": "wkt"}
```

字段已经使用标准名字时不必填写。缺少映射来源、多个字段共用同一来源列，或映射结果与已有列冲突，都会报错。整数 ID 不会通过浮点数悄悄转换。

## 轨迹文件

标准读取器支持 CSV、Parquet/GeoParquet、Shapefile、GeoPackage 和 GeoJSON。支持两种表示方式；同一文件不要混用 Point 和 LineString。

### 逐点记录

| 标准字段 | 要求 |
|---|---|
| `id` 或 `trajectory_id` | int64 轨迹 ID；一条轨迹的所有点使用同一 ID |
| `x, y` 或 Point `geometry` | 二维观测位置 |
| `sequence` | 可选整数序号，同一轨迹内唯一；提供时按它排序 |
| `timestamp` | 可选 Unix 秒数或带时区的 ISO 8601 时间 |
| `elapsed_s` | 可选相对秒数，从 0 开始且不倒退 |
| `vehicle_id` | 可选，同一轨迹内保持一致 |

未提供 `sequence` 时保留输入记录顺序，不按时间或车辆 ID 猜测顺序。至少需要两个有限坐标点；不会自动合并行程或丢弃异常点。

```csv
id,sequence,x,y
1,0,500010,3400002
1,1,500080,3400001
1,2,500180,3400003
```

### 每行一条 LineString

字段为唯一 `id` 或 `trajectory_id`，以及 `geom` 或 `geometry`。时间如提供，必须逐点对齐；CSV 中使用逗号分隔的时间列表，并按 CSV 规则引用该单元格。

```csv
id;geom;timestamp
1;LINESTRING (500010 3400002, 500080 3400001);1577836800,1577836803
```

### 时间

`timestamp` 的数字单位固定为 Unix 秒，可带小数，最多微秒精度；ISO 文本必须包含时区，例如 `2020-01-01T00:00:00Z`。内部 `Trajectory.utc_us` 保存 UTC int64 微秒。

没有绝对时间时可提供 `elapsed_s`，或配置正数 `sample_interval_s`。没有这些信息也可以匹配，此时时间保持为空。不会生成假的日期或 UTC 时间。

同时提供 UTC 和相对时间时，两者必须一致。`sample_interval_s` 仅在没有时间列时生成相对时间。所有时间必须不倒退，允许相邻点同一时刻。

### 观测来源与自定义适配器

`SourceObservation` 字段如下：

| 字段 | 含义 |
|---|---|
| `source_file` | 来源文件，必填 |
| `source_line` | 可选物理行号，从 1 开始 |
| `record_index` | 可选记录索引，从 0 开始 |
| `point_index` | 可选记录内点索引，从 0 开始 |

真实观测至少需要行号或记录索引。CSV 自动记录物理行号；二进制表和矢量文件记录其读取顺序中的记录索引。LineString 另保留几何内的点索引。

其他文件格式通过独立适配器接入，返回标准 `Trajectory`。适配器须填写 CRS、图版本、来源和 `synthetic`，准确标记观测性质。参考道路标签用于评测，与待匹配观测分开提供。

## 配置文件

完整可运行样例见 [examples/dataset.json](../examples/dataset.json)。以下配置使用随项目提供的合成示例数据：

```json
{
  "schema_version": 1,
  "dataset": "synthetic_example",
  "metric_crs": "EPSG:32632",
  "network": {
    "edges": "network.csv",
    "source_crs": "EPSG:32632",
    "fields": {"geometry": "wkt"}
  },
  "trajectories": {
    "path": "trajectories.csv",
    "source_crs": "EPSG:32632",
    "sample_interval_s": 3,
    "synthetic": true
  },
  "matching": {"mode": "M4", "sigma": 10, "r": 30, "k": 8},
  "output": {
    "path": "../results/example/match.csv",
    "format": "csv",
    "viewer": "../results/viewer/example"
  },
  "viewer": {"title": "Example road network", "attribution": "Synthetic demonstration data"}
}
```

所有配置路径都相对于配置文件目录，包括缓存和输出。CLI 显式参数覆盖对应配置值；CLI 中的相对路径以命令执行目录为基准。未知配置项会报错。

可选字段：

- `network`：`nodes, attributes, source_crs, fields, node_fields`。
- `trajectories`：`path, source_crs, fields, sample_interval_s, synthetic`。仅浏览路网时可省略整个区块；匹配时需要路径。
- `matching`：`mode, k, r, sigma, delta, reverse_tolerance, model_profile, score_mode, ubodt, csr, index, limit, seed`。参数含义与 CLI 一致。
- `output`：`path, format, metrics, viewer`，格式为 `fmm`、`csv` 或 `json`。
- `viewer`：`title, attribution, places`。地名为 `{"name":"Label","longitude":9.0,"latitude":30.0}` 对象列表，默认空列表。来源署名由数据提供者填写。

默认使用 M4，不要求 UBODT；M1/M2/M3 必须显式提供与算法图一致的 UBODT 目录。换路网、投影、几何或索引顺序后，必须重新生成 CSR、空间索引和 UBODT。普通距离矩阵不能替代含路径恢复信息的 UBODT。

## 结果文件和查看器

匹配结果支持 FMM、CSV 和 JSON 格式。配套说明文件 `<output>.manifest.json` 记录 `schema_version, crs, graph_version, format, output_sha256`，用于识别结果格式、坐标系与算法图。指标和逐轨迹来源另外写入 `metrics/`。

`MatchResult` 包含 `traj_id, matched, reason, score, opath, cpath, geometry, diag`。其中 `opath` 是逐观测选中候选，`cpath` 保留道路访问顺序和重复，`geometry` 是沿有向路网恢复并裁剪的几何。

指定 `output.viewer` 或 `--viewer-output` 时同时生成：

```text
results/viewer/<run_id>/
  viewer_manifest.json
  trajectories/<trajectory_id>/payload.json
```

`run_id` 目录名请使用英文字母、数字、下划线和连字符。

载荷字段定义如下：

| 字段 | 约定 |
|---|---|
| `apiVersion, crs` | `1`、`EPSG:4326` |
| `metricCrs` | 匹配使用的米制投影 |
| `graphVersion` | 算法图版本 |
| `networkSha256` | 标准导出中为同一图版本；查看器用它核对背景路网 |
| `gpsCoordinates` | 逐点观测位置；观测性质由 `synthetic` 和来源信息说明 |
| `pointEdgeIds, projectedCoordinates, errorsM` | 与观测点一一对应 |
| `pathEdgeIds, matchedCoordinates` | 完整有向道路路径及其几何 |
| `timestamps` | 逐点 UTC ISO 文本，或全部为 `null` |
| `timeKind` | `utc`、`relative` 或 `unknown` |
| `elapsedSeconds` | 逐点相对秒数，或全部为 `null` |
| `sourceFiles, sourceLines, sourceRecords, sourcePointIndices` | 逐点来源；不适用的字段为 `null` |
| `synthetic, dataset` | 观测性质和数据集标识 |
| `summary.outsideNetworkPoints` | 位于路网米制外接矩形之外的观测数，不代表行政区判断 |

失败结果保留观测和失败原因，完整路径为空，逐点匹配值为空；内部的部分候选不能作为成功匹配导出。完成率和投影偏移都不等于准确率，准确率需要另行定义参考标签与评测方法。

查看器每条显示轨迹支持 2–500 点、单个载荷不超过 2 MiB；每批最多 50,000 条、清单不超过 10 MiB。超过限制应由用户明确选段或分批，不会静默抽样或截断。算法本身不受 500 点显示限制。

结果读取支持批量目录和单轨迹目录。单轨迹目录须提供明确的来源标识；应用导出使用上述批量格式。背景一致性校验支持算法图版本和边文件 SHA-256 标识。UTC 时间与文件行号可独立于相对时间、记录索引使用。

## 使用方法

在项目根目录、Python 3.12+ 环境中执行：

```bash
python -m pip install -e ./fmm
python scripts/run_pipeline.py --config examples/dataset.json
python road_viewer/server.py --config examples/dataset.json --no-browser
```

服务器默认只监听 `127.0.0.1:8879`。远程使用可通过 SSH 转发端口。输出拒绝覆盖已有文件和查看器目录；再次运行时使用新的输出路径，例如：

```bash
python scripts/run_pipeline.py --config examples/dataset.json \
  --output results/example_second/match.csv \
  --viewer-output results/viewer/example_second
python road_viewer/server.py --config examples/dataset.json --results results/viewer --no-browser
```

不使用配置也可以传入标准字段文件：

```bash
python scripts/run_pipeline.py --network roads.gpkg --gps observations.csv \
  --gps-crs EPSG:4326 --metric-crs EPSG:32632 --mode M4 \
  --output results/run/match.json --output-format json \
  --viewer-output results/viewer/run
python road_viewer/server.py --edges roads.gpkg --metric-crs EPSG:32632 \
  --results results/viewer --no-browser
```

M1–M3 的缓存通过以下 Python 接口生成：

```python
from pathlib import Path
from fmm.io import read_network
from fmm.network.graph_builder import build_graph, save_csr
from fmm.spatial import build_edge_index
from fmm.precompute import manifest_for, generate_ubodt_blocks, write_ubodt

network = read_network('roads.gpkg', metric_crs='EPSG:32632')
graph = build_graph(network, backend='csr')
Path('cache').mkdir(exist_ok=True)
save_csr(graph, 'cache/graph.npz')
with build_edge_index(network, mode='disk', path='cache/index'):
    pass
delta = 3000.0
blocks = generate_ubodt_blocks(graph, list(range(graph.n_nodes)), delta)
write_ubodt(blocks, manifest_for(graph, delta), Path('cache/ubodt'), graph=graph)
```

调用匹配时提供 `--csr cache/graph.npz --index cache/index --ubodt cache/ubodt --delta 3000 --mode M1`。缓存绑定图版本，必须与匹配使用的路网一致。

## 处理限制

标准读取器将一个输入文件的记录载入内存，CLI 在内存中保存该文件的匹配结果。大规模数据应按文件或批次调用。

轨迹时间为可选信息。缺少时间的轨迹支持匹配和显示；基于速度或时长的分析需要相应的时间数据。
