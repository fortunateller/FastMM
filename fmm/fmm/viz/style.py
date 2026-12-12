"""Publication style and verified metric scale bars; no matching dependencies."""
from pathlib import Path
import math
import os
import matplotlib
matplotlib.use('Agg')
from matplotlib import pyplot as plt
from matplotlib.font_manager import FontProperties, findfont, fontManager
from matplotlib.text import Text
from fontTools.ttLib import TTFont

def _font_path():
    configured = os.environ.get('FMM_FONT_PATH')
    if configured:
        path = Path(configured)
        if not path.is_file(): raise FileNotFoundError(path)
        return path
    for family in ('Noto Sans CJK SC', 'WenQuanYi Zen Hei', 'Microsoft YaHei', 'SimHei'):
        try: return Path(findfont(FontProperties(family=family), fallback_to_default=False))
        except ValueError: pass
    return Path(findfont(FontProperties(family='DejaVu Sans')))


FONT=_font_path()
PROJECT_COLORS=('#00A3F5','#319B62','#DE3C36','#F88825','#F5C400','#9A38D7','#485368',
    '#0073AD','#237145','#A72925','#B65D10','#9F7F00','#70249F','#1F6582',
    '#498A81','#BA5379','#6C7830','#6A58A6','#8F5B35','#246BA8')


def font_setup():
    if not FONT.is_file():
        raise FileNotFoundError('Microsoft YaHei font missing: '+str(FONT))
    fontManager.addfont(str(FONT))
    fp=FontProperties(fname=str(FONT))
    plt.rcParams.update({'font.family':fp.get_name(),'axes.unicode_minus':False,
                         'pdf.fonttype':42,'ps.fonttype':42,'font.size':8})
    return fp


def verify_fonts(fig):
    fp=font_setup()
    with TTFont(str(FONT),fontNumber=0) as face:
        cmap=face.getBestCmap()
    chars=set()
    for text in fig.findobj(match=Text):
        text.set_fontproperties(FontProperties(fname=str(FONT),size=text.get_fontsize()))
        chars.update(text.get_text())
    missing=sorted(c for c in chars if not c.isspace() and ord(c)>127 and ord(c) not in cmap)
    if missing:
        raise ValueError('Set FMM_FONT_PATH to a font containing these glyphs: '+''.join(missing))
    return dict(name=fp.get_name(),path=str(FONT),missing_glyphs=[])


def scale_north(ax,bbox):
    xmin,ymin,xmax,ymax=bbox
    width,height=xmax-xmin,ymax-ymin
    target=width*.22
    power=10**math.floor(math.log10(target))
    length=max(v*power for v in (1,2,5) if v*power<=target) if target>=power else power/2
    x,y=xmin+width*.06,ymin+height*.065
    ax.plot([x,x+length],[y,y],color='#485368',lw=1.4,zorder=8)
    ax.plot([x,x],[y-height*.008,y+height*.008],color='#485368',lw=.8,zorder=8)
    ax.plot([x+length,x+length],[y-height*.008,y+height*.008],color='#485368',lw=.8,zorder=8)
    ax.text(x+length/2,y+height*.02,f'{length:g} m',ha='center',fontsize=7,color='#485368',zorder=8,
            bbox=dict(facecolor='white',edgecolor='none',alpha=.9,pad=1))
    ax.annotate('N',xy=(.08,.92),xytext=(.08,.80),xycoords='axes fraction',ha='center',
                fontsize=8,arrowprops=dict(arrowstyle='-|>',color='#485368',lw=1.2),color='#485368')
    return float(length)
