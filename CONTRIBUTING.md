# Contributing

## 开发环境

需要 Python 3.12+。在项目根目录创建环境并安装：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ./fmm pytest build
```

## 验证修改

接口和数据准备测试使用合成数据，不需要本地城市数据集：

```bash
python -m pytest tests/test_data_interface.py tests/test_prepare_shenzhen.py -q
python -m build ./fmm
```

浏览器测试：

```bash
python -m pip install playwright
python -m playwright install chromium --only-shell
python -m pytest tests/test_viewer_browser.py -q
```

## 提交修改

- 从 `main` 创建主题分支，例如 `fix/trajectory-order` 或 `feat/input-format`。
- 说明修改解决的问题、行为变化和验证结果；提交信息使用简洁英文，例如 `fix: preserve observation order`。
- 数据格式或公共接口发生变化时，同步更新 `docs/DATA_INTERFACE.md`、`docs/ARCHITECTURE.md` 和必要的示例。
- 只提交复现问题所需的合成样例。真实轨迹、路网数据、环境、缓存、结果和凭据应保存在 Git 忽略目录。

可选的 OSM 数据准备脚本依赖 `scripts/requirements-shenzhen.txt`。需要运行该脚本时单独安装其中的依赖；其单元测试不依赖真实数据。
