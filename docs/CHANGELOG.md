# Change Log

## 2026-12-12：GitHub 仓库准备

仓库使用 `main` 分支和 MIT 许可证。提交内容包括源码、文档、测试及合成示例；环境、真实数据、凭据和运行结果由 Git 忽略规则排除。

补充了贡献指南、PR 模板和自动检查。GitHub Actions 分别运行接口与数据准备测试、Python 包构建以及浏览器测试。提交前的本地完整测试为 37 项通过，源码包和 wheel 构建成功，wheel 中的 MIT 许可证与仓库许可证一致。

| 文件 | 类型 | 改了什么 |
|---|---|---|
| `.gitignore` | 修改 | 排除数据集、环境、凭据、缓存和构建结果。 |
| `.gitattributes` | 新增 | 规定文本换行和图片等二进制文件的处理方式。 |
| `LICENSE` | 新增 | 项目 MIT 许可证。 |
| `CONTRIBUTING.md` | 新增 | 开发环境、测试方法和提交约定。 |
| `.github/workflows/ci.yml` | 新增 | 在推送和 PR 时运行测试、包构建和浏览器检查。 |
| `.github/pull_request_template.md` | 新增 | 提供修改内容和验证结果的填写模板。 |
| `fmm/README.md` | 新增 | Python 包说明及项目文档入口。 |
| `fmm/LICENSE` | 新增 | Python 分发包包含的 MIT 许可证副本。 |
| `fmm/pyproject.toml` | 修改 | 补充许可证、包说明和 GitHub 项目链接。 |
| `README.md` | 修改 | 补充开发指南、仓库文件范围和许可证说明。 |
| `docs/CHANGELOG.md` | 修改 | 记录仓库准备内容与文件清单。 |

## 2026-12-12：整理项目说明文档

将架构和接口文档改为直接介绍项目功能、模块与数据规范的写法，删除迁移背景、历史对比和任务汇报。接口字段、默认值及算法行为没有改变。

同步调整了 README 和架构图说明，并修正 `ARCHITECTURE.md` 的大小写链接。检查了文档链接、接口签名、配置示例、代码示例语法、Mermaid 结构及图片格式；两张图已打开确认显示正常。

| 文件 | 类型 | 改了什么 |
|---|---|---|
| `docs/ARCHITECTURE.md` | 修改 | 按系统概览、模块关系、数据结构、运行流程、路由和可视化介绍项目，删除历史和进度说明。 |
| `docs/DATA_INTERFACE.md` | 修改 | 直接定义输入、配置和输出要求，用技术事实说明兼容格式及处理限制。 |
| `README.md` | 修改 | 更新架构链接，简化项目介绍、环境和数据准备说明。 |
| `scripts/build_architecture_figures.py` | 修改 | 调整图题和副标题，直接说明各层职责。 |
| `docs/figures/architecture_layers.svg` | 更新 | 系统分层矢量图，使用项目说明口吻。 |
| `docs/figures/architecture_layers.png` | 更新 | 同步系统分层 PNG。 |
| `docs/figures/architecture_data_flow.svg` | 更新 | 更新数据流图标题。 |
| `docs/figures/architecture_data_flow.png` | 更新 | 同步数据流 PNG。 |
| `docs/CHANGELOG.md` | 修改 | 记录文档整理内容和完整文件清单。 |

## 2026-12-12：同步架构文档

架构文档已按当前通用接口重新整理，补上配置、文件读取、坐标转换、匹配结果和查看器之间的关系。删去了旧机器路径、失效链接和过期实验数字，也修正了“模块仍在规划”和不存在的接口等旧描述。

重绘了系统分层图和端到端数据流图，各提供 SVG、PNG。8 张旧图已直接删除，没有备份。后续可以运行制图脚本更新当前两张图。

本次没有修改匹配程序或外部数据。已对照源码核对入口、数据结构和 M1–M4 行为；文档本地链接有效，主要依赖图无环，时序分支结构完整。两张 PNG 已打开检查，尺寸均为 4800 × 3300、300 dpi；SVG 的中文已转为轮廓。

| 文件 | 类型 | 改了什么 |
|---|---|---|
| `docs/architecture.md` | 修改 | 更新系统分层、通用入口、数据结构、运行时序、路由模式、结果与查看器约定。 |
| `docs/DATA_INTERFACE.md` | 修改 | 补上架构文档链接。 |
| `README.md` | 修改 | 补上系统架构入口。 |
| `docs/CHANGELOG.md` | 修改 | 记录这次架构同步及完整文件清单。 |
| `scripts/build_architecture_figures.py` | 新增 | 生成当前两张架构图，检查中文字体和文字边界。 |
| `docs/figures/architecture_layers.svg` | 新增 | 通用接口下的系统分层矢量图。 |
| `docs/figures/architecture_layers.png` | 新增 | 系统分层 PNG，供文档直接显示。 |
| `docs/figures/architecture_data_flow.svg` | 新增 | 配置、输入、匹配、结果和查看器的数据流矢量图。 |
| `docs/figures/architecture_data_flow.png` | 新增 | 数据流 PNG，供文档直接显示。 |
| `docs/figures/架构图_系统分层.svg` | 删除 | 已由新的系统分层图替代。 |
| `docs/figures/架构图_系统分层.png` | 删除 | 已由新的系统分层图替代。 |
| `docs/figures/架构图_系统分层_02.svg` | 删除 | 不再使用的旧版系统分层图。 |
| `docs/figures/架构图_系统分层_02.png` | 删除 | 不再使用的旧版系统分层图。 |
| `docs/figures/架构图_数据流.svg` | 删除 | 已由新的数据流图替代。 |
| `docs/figures/架构图_数据流.png` | 删除 | 已由新的数据流图替代。 |
| `docs/figures/架构图_数据流_02.svg` | 删除 | 不再使用的旧版数据流图。 |
| `docs/figures/架构图_数据流_02.png` | 删除 | 不再使用的旧版数据流图。 |

## 2026-12-12：通用接口实现

这次把数据入口和查看器改成了通用形式。用户准备符合规范的路网和轨迹后，填写配置文件就能运行，不需要再改代码里的城市名称、文件路径或投影编号。

保留了现有的路网、轨迹和匹配结果结构，也保留了 HMM、Viterbi 与 M1–M4 算法。没有接入成都数据，没有修改外部数据集。

主要变化：

- 路网和轨迹可以使用不同列名，由配置说明每一列对应什么字段。
- 输入数据会转换到指定的米制坐标系，不再固定使用深圳的投影。
- 时间、车辆 ID、道路等级和地名都可以省略。没有绝对时间时，不会编造日期。
- 匹配时可以同时生成查看器需要的文件，不必再单独手工整理。
- 查看器读取同一份配置，自动确定路网范围，并检查结果是否对应当前路网。
- 普通结果旁边增加说明文件，记录坐标系和路网版本。匹配耗时与查看器导出耗时分开统计。
- 增加了一套很小的合成示例，包含成功和失败两种结果。

接口细节和接入方法见 [DATA_INTERFACE.md](DATA_INTERFACE.md)。

### 验证结果

23 项自动检查全部通过。测试使用虚构数据，覆盖两个投影坐标系、M1–M4、字段映射、节点与属性文件、CSV/Parquet/GeoJSON 轨迹、三种时间情况、缓存检查、结果导出和本地 HTTP 读取。

还使用 Chromium 实际打开了页面，检查成功轨迹、失败原因、逐点时间、手机尺寸下的定位，以及路网不一致时的提示。页面没有 JavaScript 运行错误。JavaScript 文件的语法检查也通过了。

随附示例已运行：两条合成轨迹中，一条匹配成功；另一条远离路网，正确报告没有候选道路。这是功能检查，不是真实数据的准确率或性能结论。

当前服务器为验证安装了项目内的 `.venv` 环境。普通接口检查可运行：

```bash
.venv/bin/python -m pytest tests/test_data_interface.py -q
```

浏览器检查另需 Playwright 和浏览器：

```bash
python -m pip install playwright
python -m playwright install chromium --only-shell
python -m pytest tests -q
```

本次浏览器放在临时目录，实际完整检查命令是：

```bash
PLAYWRIGHT_BROWSERS_PATH=/tmp/fastmm-browsers .venv/bin/python -m pytest tests -q
```

### 修改和新增的文件

共修改 21 个原有文件，新增 14 个源码、配置、示例或文档文件，下面逐一列出。

| 文件 | 类型 | 改了什么 |
|---|---|---|
| `README.md` | 修改 | 换成当前项目的安装、运行说明，并链接接口规范和修改说明。 |
| `.gitignore` | 新增 | 排除本地环境、缓存和运行结果。 |
| `docs/DATA_INTERFACE.md` | 新增 | 写清字段、坐标、时间、来源、配置和结果要求，提供运行方法。 |
| `docs/CHANGELOG.md` | 新增 | 本文，记录改动、验证结果和文件清单。 |
| `examples/dataset.json` | 新增 | 提供不依赖任何城市的可运行配置。 |
| `examples/network.csv` | 新增 | 提供三条虚构有向道路，含两条起终点相同的道路。 |
| `examples/trajectories.csv` | 新增 | 提供两条合成轨迹，分别演示成功和失败。 |
| `fmm/fmm/crs.py` | 新增 | 统一检查工作坐标系是否为以米计的 EPSG 投影。 |
| `fmm/fmm/io/__init__.py` | 新增 | 集中提供通用文件读取和结果导出入口。 |
| `fmm/fmm/io/config.py` | 新增 | 读取配置、检查配置项，并解析相对路径。 |
| `fmm/fmm/io/network.py` | 新增 | 读取路网，处理字段映射和投影，再交给现有程序校验。 |
| `fmm/fmm/io/trajectory.py` | 新增 | 读取点表或线轨迹，处理顺序、时间和来源信息。 |
| `fmm/fmm/io/results.py` | 新增 | 将匹配结果写成查看器可直接读取的批量目录。 |
| `fmm/fmm/network/parser.py` | 修改 | 取消固定投影默认值，继续严格检查米制路网。 |
| `fmm/fmm/network/schema.py` | 修改 | 内存路网入口同样不再默认深圳投影。 |
| `fmm/fmm/network/clean.py` | 修改 | 删除深圳专用范围检查，保留通用几何和拓扑检查。 |
| `fmm/fmm/network/topology.py` | 修改 | 去掉图中的深圳名称，使用通用字体选择。 |
| `fmm/fmm/trajectory.py` | 修改 | 接受不同米制投影、可选 UTC、相对时间和文件记录索引。 |
| `fmm/fmm/hmm/calibrate.py` | 修改 | 参数标定不再只接受深圳投影。 |
| `fmm/fmm/viz/overlay.py` | 修改 | 按实际投影导出结果，使用路网版本核对背景，保留真实的时间和来源。 |
| `fmm/fmm/viz/coloring.py` | 修改 | 路段着色和诊断坐标使用实际投影，删除深圳图注。 |
| `fmm/fmm/viz/export.py` | 修改 | 去掉图注中固定的城市、投影和历史运行描述。 |
| `fmm/fmm/viz/interactive.py` | 修改 | 离线导出说明不再把所有轨迹写成真实轨迹或全市数据。 |
| `fmm/fmm/viz/style.py` | 修改 | 查找可用系统字体，也支持用 `FMM_FONT_PATH` 指定字体。 |
| `fmm/pyproject.toml` | 修改 | 补充 Parquet 和矢量文件依赖，更新测试路径和说明。 |
| `scripts/run_pipeline.py` | 修改 | 接入通用配置和读取器，支持直接导出查看器文件，结果另存坐标说明。 |
| `road_viewer/server.py` | 修改 | 与匹配入口共用路网读取方式，支持配置、可选地名和未分类道路。 |
| `road_viewer/batch_data.py` | 修改 | 校验实际投影，接受可选时间与记录索引，继续检查结果完整性。 |
| `road_viewer/matching_data.py` | 修改 | 保留旧结果读取方式，取消固定投影和深圳来源路径。 |
| `road_viewer/index.html` | 修改 | 使用通用标题、数据来源和观测时间文字，署名从配置读取。 |
| `road_viewer/map.js` | 修改 | 从配置读取地名和标题，按实际范围定位，支持水平或垂直的窄范围。 |
| `road_viewer/matching.js` | 修改 | 显示不同时间和来源信息，更新路网核对及失败提示。 |
| `road_viewer/extensions.js` | 修改 | 更新扩展接口说明，补充时间、来源和实际投影约定。 |
| `tests/test_data_interface.py` | 新增 | 检查通用文件接口、匹配、导出、缓存和 HTTP 读取。 |
| `tests/test_viewer_browser.py` | 新增 | 在真实浏览器中检查页面加载、轨迹切换、时间和错误提示。 |

### 本机生成的文件

试运行还生成了以下示例结果。这些文件属于运行输出，不是接入自己的数据时需要修改的源码。

| 文件 | 内容 |
|---|---|
| `results/example/match.csv` | 两条示例轨迹的匹配结果。 |
| `results/example/match.csv.manifest.json` | 结果的格式、坐标系、路网版本和校验值。 |
| `results/example/metrics/pipeline_run_match.json` | 本次示例运行的统计。 |
| `results/example/metrics/pipeline_run_match_trajectories.json` | 逐轨迹结果和观测来源。 |
| `results/viewer/example/viewer_manifest.json` | 查看器的示例结果清单。 |
| `results/viewer/example/trajectories/1/payload.json` | 成功轨迹的显示数据。 |
| `results/viewer/example/trajectories/2/payload.json` | 失败轨迹的显示数据。 |

`.venv/`、Python 缓存、测试缓存和安装工具产生的包信息目录也由本机生成，已排除出源码清单；其中第三方依赖文件不逐项列出。测试使用的临时路网和浏览器保存在 `/tmp`。

### 目前的范围

标准入口已经可用。成都专用读取、网页上传和大规模任务调度没有包含在这次修改中。当前按一个文件载入轨迹，大文件仍需要分批调用。查看器每条显示轨迹最多 500 点，超出时会明确报错，不会悄悄截断。
