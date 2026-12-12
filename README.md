# FastMM

基于 HMM 的地图匹配项目，包含独立 Python 算法和本地路网、匹配结果查看器。

项目通过标准字段和配置文件接收路网与轨迹，使用 HMM 和 Viterbi 完成匹配，提供 M1–M4 路由模式。

- [数据接口规范](docs/DATA_INTERFACE.md)：路网、轨迹、坐标系、配置、结果格式及使用方法。
- [系统架构](docs/ARCHITECTURE.md)：通用数据入口、算法模块、结果文件与查看器之间的关系。
- [修改记录](docs/CHANGELOG.md)：功能变更、验证结果和文件清单。
- [可运行配置](examples/dataset.json)：只使用随项目提供的虚构路网与轨迹。

## 安装

需要 Python 3.12+。可在 Linux、Windows 或其他支持依赖的系统上创建独立环境：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ./fmm
```

Windows 可用 `.venv\Scripts\Activate.ps1` 激活。使用 Conda 时，可通过 `environment.yml` 创建 `.conda-env`，并使用 PowerShell 启动器运行程序。

## 运行示例

在项目根目录执行：

```bash
python scripts/run_pipeline.py --config examples/dataset.json
python road_viewer/server.py --config examples/dataset.json --no-browser
```

浏览器打开 `http://127.0.0.1:8879`。远程服务器可通过 SSH 转发该端口。

例子有两条合成轨迹：一条可以匹配，另一条远离路网，用于演示失败原因。它们不用于评价真实场景的准确率。

结果写入 `results/`。再次运行需要更换输出路径；程序拒绝覆盖已有结果。具体命令见接口规范。

## 接入自己的数据

准备有向道路及观测轨迹，复制并填写 `examples/dataset.json`。文件字段可以映射，坐标系必须明确。查看器使用同一配置读取背景路网，确保与匹配时的图一致。

路网等级、地名、绝对时间和车辆 ID 都可以省略。没有时间时不会伪造日期。

默认使用 M4 在线路由。M1–M3 需要生成与路网及工作投影一致的 UBODT。缓存生成示例见接口规范。

静态中文绘图需要包含所用汉字的系统字体，也可通过 `FMM_FONT_PATH` 指定字体文件。

数据文件、预计算缓存和模型权重需单独准备。

## 验证

```bash
python -m pip install pytest
python -m pytest tests/test_data_interface.py -q
```

测试使用合成数据。可选浏览器检查使用 Playwright，安装方法和验证范围见[系统架构](docs/ARCHITECTURE.md#验证与维护)。

## 开发

开发环境、测试和提交说明见 [CONTRIBUTING.md](CONTRIBUTING.md)。GitHub Actions 自动运行接口测试、数据准备测试、浏览器测试和 Python 包构建。

仓库包含源码、文档、测试和合成示例。数据集、环境、缓存及运行结果由 `.gitignore` 排除。

## 许可证

源代码使用 [MIT License](LICENSE)。外部数据及第三方组件遵循各自的许可证。
