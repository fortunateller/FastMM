# Architecture

FastMM 是基于隐马尔可夫模型的地图匹配系统，提供路网处理、最短路预计算、候选道路搜索、轨迹匹配和结果可视化。路网、轨迹、字段映射、坐标系及运行参数通过文件接口和配置接入。

本文介绍系统分层、模块职责、数据结构和运行流程。数据格式及配置示例见 [Data Interface](DATA_INTERFACE.md)，安装与运行方法见 [README](../README.md)。

## 系统概览

![系统分层](figures/architecture_layers.png)

[查看 SVG](figures/architecture_layers.svg)。图中箭头表示数据流向。

| 层 | 内容 | 职责 |
|---|---|---|
| 数据层 | 用户提供的有向路网、观测轨迹、配置；运行派生的缓存和结果文件 | 提供路网、轨迹、配置及其来源信息 |
| 算法层 | `fmm.io` 读取边界，以及 `network`、`precompute`、`spatial`、`hmm` | 校验、投影、构图、候选搜索、概率评分、解码和完整路径恢复 |
| 应用层 | `scripts/run_pipeline.py`、结果导出、`viz`、`road_viewer` | 编排匹配、保存结果与统计，加载背景路网，展示保存的结果 |

### 核心模块

| 模块 | 入口与文件 | 负责什么 |
|---|---|---|
| 路网处理 `network` | [parser.py](../fmm/fmm/network/parser.py)、[schema.py](../fmm/fmm/network/schema.py)、[graph_builder.py](../fmm/fmm/network/graph_builder.py) | 严格读取标准米制路网，构造保留方向和平行边的 NetworkX/CSR 图 |
| 预计算与查询 `precompute` | [dijkstra.py](../fmm/fmm/precompute/dijkstra.py)、[ubodt.py](../fmm/fmm/precompute/ubodt.py)、[query.py](../fmm/fmm/precompute/query.py) | 有界最短路、UBODT 生成与列式存储、查询及路径恢复 |
| 候选搜索 `spatial` | [index.py](../fmm/fmm/spatial/index.py)、[search.py](../fmm/fmm/spatial/search.py)、[project.py](../fmm/fmm/spatial/project.py) | 空间索引、按真实几何距离筛选候选、沿有向道路投影 |
| 地图匹配 `hmm` | [emission.py](../fmm/fmm/hmm/emission.py)、[transition.py](../fmm/fmm/hmm/transition.py)、[viterbi.py](../fmm/fmm/hmm/viterbi.py)、[match.py](../fmm/fmm/hmm/match.py) | 发射与转移评分、Viterbi、最优候选链、完整道路路径与几何 |
| 可视化 `viz` | [overlay.py](../fmm/fmm/viz/overlay.py)、[coloring.py](../fmm/fmm/viz/coloring.py)、[export.py](../fmm/fmm/viz/export.py)、[interactive.py](../fmm/fmm/viz/interactive.py) | 消费已生成结果，转换 WGS84、着色、静态绘图和离线 HTML 封装 |

`fmm.io` 负责数据适配与结果写入，CLI 组织算法调用。`road_viewer` 通过文件和 HTTP 读取结果，使用 Canvas 绘制路网与轨迹。

## 模块关系

### 数据适配

用户文件首先经过 [fmm.io](../fmm/fmm/io/__init__.py)：

| 文件 | 作用 |
|---|---|
| [config.py](../fmm/fmm/io/config.py) | 读取 `schema_version: 1` 配置；检查配置项；按配置所在目录解析相对路径 |
| [network.py](../fmm/fmm/io/network.py) | 读取矢量文件或 WKT 表，映射字段，显式转换坐标，调用路网解析器完成校验 |
| [trajectory.py](../fmm/fmm/io/trajectory.py) | 读取点表或 LineString，处理观测顺序、时间、来源和投影，返回共享 `Trajectory` |
| [results.py](../fmm/fmm/io/results.py) | 通过 `ViewerBatchWriter` 将普通匹配结果写成查看器支持的批量目录 |
| [crs.py](../fmm/fmm/crs.py) | 检查匹配坐标系是具有 EPSG 编码、横向单位为米的投影 |

`read_network()` 根据来源坐标系和目标坐标系执行重投影。`network.load_network()` 和 `NetworkData.from_gdf()` 接收已经投影的标准路网；`expected_crs=None` 时校验数据本身的米制投影，指定该参数时还会检查坐标系是否一致。

### 调用关系

下图展示主要模块间的调用关系，箭头从调用者指向被调用者。

<!-- dependency:start -->
```mermaid
flowchart TD
    CLI["run_pipeline.py：匹配编排"] --> CONFIG["io.config：读取配置"]
    CLI --> READ["io.network / io.trajectory：标准读取"]
    CONFIG --> CRS["crs：米制投影检查"]
    READ --> CRS
    READ --> NET["network：校验与图构建"]
    CLI --> NET
    CLI --> SPA["spatial：索引与候选投影"]
    CLI --> PRE["precompute：UBODT 与路由"]
    CLI --> HMM["hmm：评分、解码与恢复"]
    HMM --> SPA
    HMM --> PRE
    SPA --> NET
    PRE --> NET
    CLI --> WRITER["io.results：批量结果写入"]
    WRITER --> VIZ["viz：结果与坐标转换"]
    WRITER --> FILES["viewer_manifest.json + payload.json"]
    SERVER["road_viewer/server.py"] --> CONFIG
    SERVER --> READ
    SERVER --> FILES
    CANVAS["浏览器 Canvas"] --> SERVER
```
<!-- dependency:end -->

### 模块边界

- `hmm` 不调用可视化；`precompute` 不回调 HMM；路网解析不加载 UBODT。
- `viz` 的结果转换和绘图不运行匹配；标准批量写入由 `io.results` 组织。
- 查看器与 CLI 共用路网读取规则。网页请求只读取结果，不触发 HMM 或预计算。
- `road_viewer` 使用 `fmm.io` 的路网读取入口；包初始化包含算法模块导入，HTTP 请求处理负责读取和展示数据。
- [types.py](../fmm/fmm/types.py) 汇总导出类型，并导入相应模块。类型定义分别位于路网、轨迹、候选、预计算和匹配模块。

扩展文件格式时，在数据适配层实现读取器并返回标准记录。候选搜索、概率评分、Viterbi 和 Canvas 通过标准记录访问数据。

## 数据结构

### 路网与索引

类型定义见 [network/schema.py](../fmm/fmm/network/schema.py) 和 [graph_builder.py](../fmm/fmm/network/graph_builder.py)。

| 结构 | 主要字段 | 约定 |
|---|---|---|
| `Edge` | `eid, source, target, geometry, length` | 外部 int64 ID；二维 LineString 朝向 `source → target`；`length` 为投影后几何米长 |
| `Node` | `nid, x, y` | 外部 int64 节点 ID，位置与道路端点一致 |
| `NetworkData`，别名 `Network` | `edges, nodes, srid`、双向 ID/位置映射、`manifest, diagnostics` | 保存标准路网；映射复制后只读；不合并平行道路 |
| `GraphManifest` | `crs, units`、节点/边/几何校验值、`graph_version` | 描述算法图，绑定投影、ID 顺序与几何 |
| `CSRGraph` | `node_ids, index, targets, weights, edge_ids`、两组桥接数组及版本 | 节点按外部 ID 排序；平行边不求和、不去重；持久化数组和图版本都校验 |

边文件的标准字段为 `id, source, target, geometry`。节点表可以省略，但同一节点的端点必须能够一致推导；`highway`、名称、车辆 ID 和地名都不是算法接入的必要条件。

道路的外部 `eid`、`NetworkData` 中的位置和 CSR 中的边槽不是同一个编号。`node_network_indices`、`edge_network_indices` 用来桥接不同位置；UBODT 查询使用 CSR 节点行，恢复得到 CSR 边槽，再通过 `edge_ids` 输出外部道路 ID。

换路网、工作投影、几何或排列后，应重新生成相关 CSR、空间索引和 UBODT。缓存的图版本和文件校验必须通过，才能用于匹配。

### 观测与来源

匹配流程使用 [fmm/trajectory.py](../fmm/fmm/trajectory.py) 中的共享类型：

| 字段 | 含义 |
|---|---|
| `trajectory_id, vehicle_id` | 轨迹 int64 ID；车辆标识可为空字符串 |
| `xy` | 至少两个有限二维点，已经转换到路网的米制投影 |
| `utc_us` | 对齐观测的 UTC int64 微秒数组，或 `None` |
| `elapsed_s` | 从 0 开始且不倒退的相对秒数数组，或 `None` |
| `crs, graph_version` | 必须明确，并与用于匹配的路网一致 |
| `dataset, synthetic` | 数据集标识和合成观测标记 |
| `sources` | 与观测逐点对齐的 `SourceObservation` |

`SourceObservation` 包含 `source_file`，以及可选的 `source_line`、`record_index`、`point_index`。物理行号从 1 开始，记录及点索引从 0 开始。真实观测至少需要文件行号或记录索引。CSV 记录物理行号，二进制和矢量文件使用记录索引。

时间支持 UTC、相对时间和未知三种情况。没有日期时不构造虚假的 UTC；如果 UTC 与相对时间同时存在，两者须一致。文件读取器只在提供 `sequence` 时按它排序，否则保留输入顺序，不按车辆或时间猜测行程。

[hmm/calibrate.py](../fmm/fmm/hmm/calibrate.py) 定义用于参数标定的 `Trajectory` 和 `MatchResult`；标定调用使用这组类型，匹配与导出使用共享观测及生产匹配结果。

### 候选与匹配结果

| 结构 | 定义位置 | 含义 |
|---|---|---|
| `Candidate` | [spatial/search.py](../fmm/fmm/spatial/search.py) | `point_id, eid, proj_x, proj_y, offset, dist`，以及索引和图版本；`offset` 沿道路方向，`dist` 是观测到投影点的米距 |
| `UBRecord`，别名 `UBODTRecord` | [precompute/ubodt.py](../fmm/fmm/precompute/ubodt.py) | `source, target, next_n, prev_n, next_e, distance_m`；其中节点和边均为 CSR 内部位置 |
| `RouteDistance` | [precompute/query.py](../fmm/fmm/precompute/query.py) | `value_m, kind, route_key, edge_indices`；明确区分精确距离、估计、不可达和范围外 |
| `MatchResult` | [hmm/match.py](../fmm/fmm/hmm/match.py) | `traj_id, matched, opath, cpath, geometry, score, reason, diag` |

`Candidate` 提供 `x/y`、`distance_m/offset_m` 等只读别名。它的节点位置属于 `NetworkData`，不能直接当成 CSR 行传给 UBODT。

`opath` 是逐观测选中的候选，`cpath` 是完整道路访问序列，保留重复道路。`geometry` 沿有向道路恢复并裁剪到起终投影点，不以投影点间的直线代替缺失道路。

`MatchResult` 是可变 dataclass。失败的内部结果可以保留部分候选用于诊断；导出到查看器时，完整路径为空，逐点匹配数组为空值，不能把这些候选当成成功结果。

## 配置与接口

### 配置

完整格式见 [接口规范](DATA_INTERFACE.md)，可运行配置见 [examples/dataset.json](../examples/dataset.json)。

| 配置区块 | 控制内容 |
|---|---|
| `schema_version, dataset` | 配置版本与数据集标识 |
| `metric_crs` | 匹配使用的 EPSG 米制投影，配置文件中必填 |
| `network` | 边、节点、属性路径，来源 CRS，`fields` 和 `node_fields` |
| `trajectories` | 文件、来源 CRS、字段映射、可选采样间隔和合成标记 |
| `matching` | M1–M4、候选和概率参数、UBODT/CSR/索引路径、读取数量等 |
| `output` | 普通结果、格式、统计及可选查看器批量目录 |
| `viewer` | 标题、可选地名与数据署名 |

配置中的路径以配置文件所在目录为基准；CLI 显式参数覆盖对应配置值，其相对路径以命令执行目录为基准。省略节点表时从边端点推导节点；属性表为可选输入。

字段映射方向是“标准字段 → 原始列名”。带 CRS 的文件必须与声明一致；经纬度数据由文件入口统一投影。算法距离使用米；网页接收 WGS84 经纬度，Web Mercator 只用于显示。系统不负责 GCJ-02、BD-09 自动纠偏。

### 主要接口

下表列出主流程和扩展功能的接口。参数说明见对应源码和 [Data Interface](DATA_INTERFACE.md)。

| 模块 | 入口 | 结果与边界 |
|---|---|---|
| 配置 | `load_config(path)` | 版本化配置与已解析路径 |
| 文件适配 | `read_network(...)` | 经映射、投影、严格校验的 `NetworkData` |
| 文件适配 | `read_trajectories(...)` | `list[Trajectory]`；一个文件的记录载入内存 |
| 标准路网 | `load_network(...)`、`NetworkData.from_gdf(...)` | 只接受已投影、方向明确的标准数据 |
| 路网诊断 | `clean_network`、`analyze_topology`、`audit_topology` | 默认诊断，不自动裁图或删边 |
| 显式打断 | `find_unsplit_intersections`、`split_edges_at_nodes` | 平面相交只是候选；打断需要明确拓扑证据 |
| 图与边权 | `build_graph`、`to_networkx`、`to_csr`、`save_csr`、`load_csr`、`compute_lengths`、`build_weights` | 主路由使用几何米长；估算通行时间是独立扩展，不直接混用到米制缓存 |
| 最短路 | `dijkstra_sssp`、`dijkstra_all_sources` | 可指定距离上界；前驱使用 CSR 内部位置 |
| 预计算 | `manifest_for`、`generate_ubodt_blocks`、`generate_ubodt`、`write_ubodt`、`open_ubodt` | 写入须提供图用于校验；完成后发布 manifest |
| 路由查询 | `lookup_ub`、`lookup_ub_batch`、`get_ub`、`shortest_route`、`reconstruct_route`、`resolve_route` | 明确区分查表、在线路由、估计与失败 |
| 空间索引 | `build_edge_index`、`load_edge_index` | 内存或磁盘索引，校验图版本与来源 |
| 候选投影 | `search_candidates`、`search_candidates_batch`、`project_points_to_lines` | 真实几何距离过滤，保留空候选层和观测位置 |
| HMM 评分 | `emission_probability`、`log_emission_probability`、`candidate_distance`、`candidate_distance_matrix`、`transition_probability_batch` | 支持 `paper_ratio` 与 `official_compat` 模型选择 |
| 解码与恢复 | `viterbi_decode`、`match_trajectory`、`build_cpath`、`build_geometry` | 生成状态明确的生产 `MatchResult` |
| 标定 | `prepare_trajectories`、`calibrate_sigma`、`calibrate_reverse_tolerance`、`evaluate_matching` | 使用标定专用类型与代理指标，不等于独立真值评测 |
| 查看器导出 | `to_viewer_v1`、`ViewerBatchWriter.add/finish`、`export_overlay` | 转换并保存匹配结果 |
| 可视化扩展 | `assign_colors_by_edge`、`road_occurrences`、`candidate_diagnostics`、`plot_before_after`、`export_paper_figure`、`export_colored_html` | 稳定道路配色、候选诊断、静态及离线显示 |

## 运行流程

![端到端数据流](figures/architecture_data_flow.png)

[查看 SVG](figures/architecture_data_flow.svg)。同一份路网读取规则分别用于算法和背景显示，匹配结果先写入文件，再由查看器读取。

[run_pipeline.py](../scripts/run_pipeline.py) 的执行流程为：读取配置和 CLI 参数，加载标准路网，构建或加载 CSR 与空间索引，按模式打开 UBODT，读取轨迹，逐条匹配，保存普通结果与统计，并按需写查看器文件。统计中匹配耗时与查看器转换写入耗时分开记录。

<!-- sequence:start -->
```mermaid
sequenceDiagram
    autonumber
    participant A as run_pipeline.py
    participant I as fmm.io
    participant N as network
    participant S as spatial
    participant P as precompute
    participant H as hmm
    participant W as ViewerBatchWriter / viz
    A->>I: load_config（可选）与 read_network
    I->>N: 映射、投影后严格解析
    N-->>A: NetworkData + GraphManifest
    A->>N: 构建或加载 CSR
    A->>S: 构建或加载空间索引
    opt M1 / M2 / M3
        A->>P: open_ubodt（核对图、阈值与缓存）
    end
    A->>I: read_trajectories
    I-->>A: 标准 Trajectory 列表
    loop 每条轨迹
        A->>H: match_trajectory(xy, trajectory_id, ...)
        H->>S: 搜索候选并投影
        S-->>H: 保留观测位置的候选层
        H->>H: 计算发射和相邻候选转移评分
        H->>P: 按模式批量获取所需端点路距
        P-->>H: 精确 / 估计 / 不可达 / 范围外
        H->>H: Viterbi 解码
        opt M2 选中连接为非精确状态
            H->>H: 整条轨迹按 M1 重新解码
        end
        H->>P: 恢复选中候选之间的道路连接
        H->>H: 检查有向连通，裁剪道路几何
        H-->>A: MatchResult
        opt 指定 viewer_output
            A->>W: add(trajectory, result)
            W->>W: WGS84 转换、来源核对、写 payload
        end
    end
    A->>A: 保存普通结果、结果说明和统计
    opt 指定 viewer_output
        A->>W: finish（最后写 viewer_manifest.json）
    end
```
<!-- sequence:end -->

匹配失败时返回失败状态和诊断信息，不输出完整道路几何。查看器作为独立服务启动，读取已发布清单和所选轨迹。

## 路由与错误处理

### UBODT

UBODT 用于候选转移评分所需的节点距离查询，以及解码后的道路连接恢复。查询次数取决于候选数量和被选中连接的路径长度。

同边前进、同节点等情形可直接计算。M4 不查 UBODT；M1 的在线回退连接也不要求再从缺失表项恢复。路径恢复检查道路方向、第一跳、后缀和长度。

### 路由模式

| 模式 | 距离来源 | 最终路径行为 |
|---|---|---|
| M1 | 查表命中用精确距离；普通 MISS 时在线 Dijkstra | 用精确连接恢复完整道路路径 |
| M2 | 表缺项时使用带明确状态的上界估计 | 选中连接为非精确状态时，整条轨迹按 M1 重新解码，再恢复路径 |
| M3 | 表缺项时使用带明确状态的上界估计 | 选中连接为非精确状态则失败；不以在线 Dijkstra 补齐 |
| M4 | 在线 Dijkstra，不加载 UBODT | 作为不依赖预计算表的默认模式 |

CLI 默认 M4；M1–M3 必须显式提供与路网一致的 UBODT，`delta` 必须与表一致。普通 MISS 既可能由距离上界截断引起，也可能是不可达，不能仅凭缺项断定真实距离超过上界。范围外查询和损坏缓存不能用估计距离掩盖。M2 在选中连接为非精确状态时重新解码；路径恢复错误返回失败状态。

`paper_ratio` 和 `official_compat` 是评分配置，不是额外的路由模式。论文罚因子与官方后退容许比例不能混称为同一参数。

### 失败状态与异常

业务失败保存在 `matched=False`、`reason` 和 `diag` 中，例如 `no_candidates`、`empty_candidates`、`all_transitions_impossible`、`gap_exceeds_delta`、`path_recovery_failed`。失败结果不输出完整 `cpath` 或道路几何。

输入、坐标和版本错误使用 [errors.py](../fmm/fmm/errors.py) 中的异常：`SchemaError`、`NetworkSchemaError`、`NetworkCRSError`、`CRSVersionError`、`GraphVersionError`、`IntegrityError`。资源预算错误 `ResourceBudgetError` 定义于 `precompute.ubodt`。配置或数值错误还可能抛出 `ValueError`，已有输出抛出 `FileExistsError`，文件系统错误保留 `OSError`。

业务失败通过结果状态返回；输入错误、版本冲突和缓存损坏通过异常报告。

## 结果与可视化

### 结果文件

匹配结果支持 FMM、CSV 和 JSON 格式，配套 `<output>.manifest.json`，记录格式、工作 CRS、图版本和结果文件校验值。统计和逐轨迹来源保存在 `metrics/`。

可选的查看器目录为：

```text
results/viewer/<run_id>/
  viewer_manifest.json
  trajectories/<trajectory_id>/payload.json
```

`ViewerBatchWriter.add()` 逐条写结果，`finish()` 最后写清单；中断后没有完整清单的目录不会被作为完整批次列出。输出和缓存使用新文件或新目录，拒绝覆盖已有结果。

### 查看器协议

查看器使用 `viewer-batch-v1` 目录格式和 `apiVersion: 1` 载荷，显示坐标为 WGS84。关键字段约定如下：

- `metricCrs` 指定路网和匹配结果使用的米制投影。
- 标准导出的 `networkSha256` 与 `graphVersion` 都使用算法图版本；后台元信息 `sourceSha256` 使用同一值。背景标识也支持边文件的 SHA-256 校验值。
- `timestamps` 可以全部为 `null`；`timeKind` 为 `utc`、`relative` 或 `unknown`，`elapsedSeconds` 保留可用的相对时间。
- `sourceFiles/sourceLines/sourceRecords/sourcePointIndices` 逐点对齐。来源支持文件行号、记录索引和点索引。
- `gpsCoordinates` 表示观测坐标；观测性质由 `synthetic` 和数据来源说明。
- `pathEdgeIds` 保留访问顺序和重复；`projectedCoordinates` 是离散投影点，不是完整路线。失败时路径为空，逐点匹配信息为 `null`。

可选 `pathSegments` 和 `candidateDiagnostics` 由着色、诊断辅助接口提供。标准 CLI 批量导出不会自动附加这两种扩展；Canvas 也能直接显示基础结果。离线 HTML 封装由应用显式提供显示背景和结果，需单独调用导出接口。

### HTTP 接口

| 请求 | 用途 |
|---|---|
| `GET /api/meta` | 路网加载状态、范围、投影、来源、标题与地名 |
| `GET /api/roads?bbox=...&zoom=...` | 请求视窗的显示道路 |
| `GET /api/matches` | 可读取的结果批次 |
| `GET /api/matches/<run_id>/trajectories?page=...&page_size=...` | 分页列出轨迹，可筛选 |
| `GET /api/matches/<run_id>/<trajectory_id>` | 读取一条保存的轨迹结果 |

[server.py](../road_viewer/server.py) 加载背景，[matching_data.py](../road_viewer/matching_data.py) 适配目录，[batch_data.py](../road_viewer/batch_data.py) 校验和分页；[map.js](../road_viewer/map.js) 与 [matching.js](../road_viewer/matching.js) 负责 Canvas 和轨迹交互。

每段显示 2–500 点，单载荷最多 2 MiB；每批最多 50,000 条，清单最多 10 MiB；分页每页最多 100 条，分页数据最多 256 KiB。道路视窗最多显示 20,000 条边，响应受 8 MiB 预算限制。这些显示限制不改变算法路网或道路编号，也不意味着算法只能处理 500 点轨迹。

显示适用于纬度 ±85° 内、不跨越日期变更线的区域。地图标题、地名、署名和范围来自配置或实际路网；缺少 `highway` 时按未分类道路显示。服务默认监听 `127.0.0.1:8879`。

## 处理限制

- 文件读取器将单个输入文件的轨迹载入内存，CLI 保存该文件的匹配结果。大规模数据应按文件或批次运行。
- 查看器按轨迹段分页读取结果；每段点数、单载荷和清单大小须满足显示限制。
- 完成率表示成功恢复完整道路路径的比例，投影偏移表示几何距离；准确率评测需要独立参考标签。
- 外部官方表转换接口 [official.py](../fmm/fmm/precompute/official.py) 需要解码器及其运行环境。自研 UBODT 生成使用项目内的 Dijkstra 和列式存储接口。

## 验证与维护

### 接口检查

测试使用合成路网和轨迹，覆盖数据读取、字段映射、坐标转换、时间与来源、路由模式、缓存、结果导出和 HTTP 接口。相关用例见 [test_data_interface.py](../tests/test_data_interface.py)。

```bash
python -m pip install pytest
python -m pytest tests/test_data_interface.py -q
```

浏览器用例 [test_viewer_browser.py](../tests/test_viewer_browser.py) 检查轨迹显示、逐点信息、移动端定位和背景一致性：

```bash
python -m pip install playwright
python -m playwright install chromium --only-shell
python -m pytest tests -q
```

### 示例运行

从项目根目录、Python 3.12+ 环境执行：

```bash
python -m pip install -e ./fmm
python scripts/run_pipeline.py --config examples/dataset.json
python road_viewer/server.py --config examples/dataset.json --no-browser
```

示例使用合成路网和轨迹，覆盖成功匹配和无候选道路两种情况。输出目录须使用尚不存在的路径。完整命令与缓存生成方法见 [DATA_INTERFACE.md](DATA_INTERFACE.md)。

### 图表维护

图由 [build_architecture_figures.py](../scripts/build_architecture_figures.py) 生成：

```bash
.venv/bin/python scripts/build_architecture_figures.py
```

脚本只更新本文使用的两张图，各输出 SVG 与 PNG。PNG 为 4800 × 3300、300 dpi；SVG 将字形写成轮廓，便于跨机器显示。中文字体优先使用系统字体，也可通过 `FMM_FONT_PATH` 指定。

维护接口时同步 [DATA_INTERFACE.md](DATA_INTERFACE.md)、模块关系图和运行时序图。
