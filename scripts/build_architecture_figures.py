"""Render the architecture documentation figures as SVG and 300 dpi PNG.

Run from any directory with the project's Python environment. The output
contains architecture_layers and architecture_data_flow in both formats.
"""
import argparse
import os
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
from matplotlib import pyplot as plt
from matplotlib.font_manager import FontProperties, findfont
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 1600, 1100
INK, MUTED, LINE = '#223448', '#536579', '#9eacba'


def choose_font():
    configured = os.environ.get('FMM_FONT_PATH')
    if configured:
        path = Path(configured)
        if not path.is_file():
            raise FileNotFoundError(path)
        return path
    for name in ('Noto Sans CJK SC', 'Microsoft YaHei', 'WenQuanYi Zen Hei', 'SimHei'):
        try:
            return Path(findfont(FontProperties(family=name), fallback_to_default=False))
        except ValueError:
            pass
    raise RuntimeError('Set FMM_FONT_PATH to a font supporting Chinese text')


class Diagram:
    def __init__(self, title, subtitle, font):
        self.fig, self.ax = plt.subplots(figsize=(16, 11), dpi=100)
        self.fig.subplots_adjust(left=0, right=1, top=1, bottom=0)
        self.ax.set(xlim=(0, WIDTH), ylim=(HEIGHT, 0))
        self.ax.axis('off')
        self.font = font
        self.texts = []
        self.title = title
        self.text(60, 42, title, size=24)
        self.text(60, 95, subtitle, size=13, color=MUTED)

    def text(self, x, y, value, *, size=14, color=INK, ha='left'):
        artist = self.ax.text(x, y, value, fontproperties=self.font, fontsize=size,
                              color=color, va='top', ha=ha, linespacing=1.65)
        self.texts.append(artist)
        return artist

    def box(self, x, y, width, height, title, body, *, fill='#f5f7fa'):
        self.ax.add_patch(FancyBboxPatch((x, y), width, height,
            boxstyle='round,pad=0,rounding_size=8', linewidth=.9,
            edgecolor='#cbd4dd', facecolor=fill, zorder=2))
        self.text(x+18, y+16, title, size=16)
        self.text(x+18, y+51, body, size=12, color=MUTED)

    def arrow(self, points, label=None, label_xy=None):
        for start, end in zip(points[:-2], points[1:-1]):
            self.ax.plot([start[0], end[0]], [start[1], end[1]], color=LINE, lw=1.2, zorder=1)
        self.ax.add_patch(FancyArrowPatch(points[-2], points[-1], arrowstyle='-|>',
            mutation_scale=15, linewidth=1.2, color=LINE, zorder=1))
        if label:
            self.text(*label_xy, label, size=11, color=MUTED)

    def save(self, directory, stem, cmap):
        missing = sorted({c for text in self.texts for c in text.get_text()
                          if not c.isspace() and ord(c) not in cmap})
        if missing:
            raise RuntimeError('Font lacks glyphs: '+''.join(missing))
        self.fig.canvas.draw()
        canvas = self.fig.canvas.get_renderer()
        for text in self.texts:
            bounds = text.get_window_extent(canvas)
            if bounds.x0 < 0 or bounds.y0 < 0 or bounds.x1 > self.fig.bbox.width or bounds.y1 > self.fig.bbox.height:
                raise RuntimeError(f'Text outside figure: {text.get_text()}')
        metadata = {'Title':self.title, 'Description':'FastMM generic data interface architecture',
                    'Creator':'scripts/build_architecture_figures.py'}
        self.fig.savefig(directory/f'{stem}.svg', format='svg', metadata=metadata, facecolor='white')
        self.fig.savefig(directory/f'{stem}.png', format='png', dpi=300, facecolor='white',
                         metadata={'Title':self.title, 'Description':metadata['Description']})
        plt.close(self.fig)
        print(directory/f'{stem}.svg')
        print(directory/f'{stem}.png')


def layers(font):
    d = Diagram('FastMM：系统分层', '数据适配器统一输入格式与坐标系，算法层执行匹配，应用层展示结果。', font)
    d.text(60, 155, '数据层', size=18)
    d.box(60, 202, 460, 112, 'dataset.json', '路径、字段映射、坐标系、参数、显示信息')
    d.box(570, 202, 460, 112, '有向路网', '边表；节点表与独立属性表可选')
    d.box(1080, 202, 460, 112, '观测轨迹', '逐点记录或 LineString；时间可选')
    d.arrow([(800,314),(800,402)], '读取与转换', (824,340))
    d.text(60, 355, '算法层', size=18)
    d.box(60, 402, 1480, 105, 'fmm.io：通用文件入口',
          'load_config / read_network / read_trajectories → NetworkData + Trajectory；统一到显式米制投影。', fill='#eaf2f8')
    modules = [
        ('network', '校验、诊断与图构建\nGraphManifest / CSRGraph'),
        ('precompute', '有界 Dijkstra / UBODT\n距离查询与路径恢复'),
        ('spatial', '空间索引与候选检索\n有向道路投影与偏移'),
        ('hmm', '概率评分与 Viterbi\n完整道路路径及几何'),
    ]
    for i,(title,body) in enumerate(modules):
        x=60+i*380
        d.arrow([(x+170,507),(x+170,558)])
        d.box(x,558,340,140,title,body)
    d.arrow([(800,698),(800,793)], 'MatchResult 与诊断', (824,723))
    d.text(60, 745, '应用层', size=18)
    d.box(60,793,460,150,'scripts/run_pipeline.py','组织匹配、普通结果与统计\n可选 ViewerBatchWriter 导出')
    d.box(570,793,460,150,'viz：结果可视化','WGS84 结果转换、着色\n静态图片与离线 HTML')
    d.box(1080,793,460,150,'road_viewer：本地查看器','同一配置加载背景路网\n读取已保存结果，Canvas 展示')
    d.arrow([(520,870),(570,870)])
    d.arrow([(1030,870),(1080,870)])
    d.text(60,1000,'图中箭头表示数据供给；Python 调用关系见架构文档的模块依赖图。',size=13,color=MUTED)
    d.text(60,1040,'缓存必须匹配图版本；网页请求不会重新运行地图匹配。',size=13,color=MUTED)
    return d


def data_flow(font):
    d = Diagram('FastMM：端到端数据流', '匹配入口和查看器共用路网读取规则；结果文件连接计算与展示。', font)
    d.box(590,155,420,105,'dataset.json','配置相对路径、字段和工作坐标系')
    d.box(60,330,420,110,'有向路网文件','id / source / target / geometry')
    d.box(590,330,420,110,'fmm.io：读取与校验','load_config + 两个数据读取器',fill='#eaf2f8')
    d.box(1120,330,420,110,'观测轨迹文件','id / 顺序 / 坐标；可选时间和来源')
    d.arrow([(800,260),(800,330)])
    d.arrow([(480,385),(590,385)])
    d.arrow([(1120,385),(1010,385)])
    d.box(590,510,420,110,'标准内存数据','NetworkData + Trajectory\n相同米制 CRS 与 graph_version')
    d.arrow([(800,440),(800,510)])
    d.box(60,720,420,130,'匹配所需的图与缓存','CSRGraph + EdgeIndex\nM1 / M2 / M3 另需 UBODT')
    d.box(590,720,420,130,'HMM 匹配与恢复','候选 → 概率 → Viterbi\n完整路径 → MatchResult')
    d.box(1120,720,420,130,'保存结果','FMM / CSV / JSON + manifest\n可选 viewer-batch-v1 目录')
    d.arrow([(590,565),(270,565),(270,720)])
    d.arrow([(800,620),(800,720)])
    d.arrow([(480,785),(590,785)])
    d.arrow([(1010,785),(1120,785)])
    d.box(1120,945,420,105,'road_viewer：只读 HTTP API','校验背景、结果及逐点数据')
    d.box(590,945,420,105,'浏览器 Canvas','路网、观测、路径、失败原因')
    d.arrow([(1330,850),(1330,945)],'读取结果目录',(1350,880))
    d.arrow([(1120,998),(1010,998)])
    d.arrow([(1010,565),(1570,565),(1570,998),(1540,998)],'同一份标准路网作为背景',(1100,527))
    d.text(60,925,'缓存和结果有独立检查。\n换路网或投影后重建缓存。\n超出显示限制时明确选段或分批。',size=13,color=MUTED)
    return d


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir',type=Path,default=ROOT/'docs/figures')
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True,exist_ok=True)
    font_path = choose_font()
    with TTFont(str(font_path),fontNumber=0) as font_file:
        cmap = font_file.getBestCmap()
    font = FontProperties(fname=str(font_path))
    plt.rcParams['svg.fonttype'] = 'path'
    for stem, build in [('architecture_layers',layers),('architecture_data_flow',data_flow)]:
        build(font).save(args.output_dir,stem,cmap)


if __name__ == '__main__':
    main()
