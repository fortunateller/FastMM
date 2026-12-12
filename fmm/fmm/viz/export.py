"""Publication exports with exclusive files and machine-readable numeric ledgers.

Application code supplies the already loaded read-only network and source paths;
this module never imports a matcher, router, parser or UBODT implementation.
"""
from pathlib import Path
import hashlib
import json
import math
import re
import shutil
import numpy as np
from matplotlib import pyplot as plt
from matplotlib.collections import LineCollection
from PIL import Image
from .style import font_setup,verify_fonts,scale_north


def _sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def _write(path,value):
    with Path(path).open('x',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2,allow_nan=False)
        stream.write('\n')


def export_paper_figure(fig,name: str,*,out_dir: str='results/figures/paper',
                        formats: tuple[str,...]=('png','pdf'),dpi: int=300,
                        caption: str|None=None) -> list[str]:
    if not re.fullmatch(r'[\w-]+',name) or name in {'.','..'}:
        raise ValueError('Safe figure stem required')
    if type(dpi) is not int or dpi<300:
        raise ValueError('Publication PNG requires at least 300 dpi')
    if not formats or len(set(formats))!=len(formats) or any(f not in {'png','pdf'} for f in formats):
        raise ValueError('Unique png/pdf formats required')
    folder=Path(out_dir); folder.mkdir(parents=True,exist_ok=True)
    outputs=[folder/(name+'.'+f) for f in formats]
    caption_path=folder/(name+'.caption.txt'); meta_path=folder/(name+'.meta.json')
    for path in [*outputs,caption_path,meta_path]:
        if path.exists():
            raise FileExistsError('Refusing to overwrite '+str(path))
    width_cm=fig.get_figwidth()*2.54
    target=8. if width_cm<12 else 16.
    aspect=fig.get_figheight()/fig.get_figwidth()
    fig.set_size_inches(target/2.54,target/2.54*aspect)
    font=verify_fonts(fig)
    fig.canvas.draw()
    font=verify_fonts(fig)
    for path in outputs:
        with path.open('xb') as stream:
            fig.savefig(stream,format=path.suffix[1:],dpi=dpi,facecolor='white')
    if caption is not None:
        caption_path.write_text(caption+'\n',encoding='utf-8')
    else:
        caption_path.write_text('图注未提供，须由调用者补充来源后再用于论文。\n',encoding='utf-8')
    metadata=dict(getattr(fig,'_paper_metadata',{}))
    metadata.update(font=font,width_cm=target,height_cm=fig.get_figheight()*2.54,dpi=dpi,
        text=[text.get_text() for text in fig.findobj() if hasattr(text,'get_text') and text.get_text()],
        caption=caption,files={p.name:dict(size_bytes=p.stat().st_size,sha256=_sha(p)) for p in outputs})
    if 'png' in formats:
        with Image.open(folder/(name+'.png')) as image:
            image.load()
            metadata['png_size']=list(image.size); metadata['png_dpi']=list(image.info['dpi'])
    _write(meta_path,metadata)
    print('Figure:',str(folder/name),'font:',font['name'],'dpi:',dpi,flush=True)
    return [str(p) for p in [*outputs,caption_path,meta_path]]


def _reuse(source,folder,name,caption):
    source=Path(source); target=folder/(name+'.png')
    if target.exists():
        raise FileExistsError(target)
    with Image.open(source) as original:
        original.load(); dpi=original.info.get('dpi')
        # A source with no DPI metadata is reused pixel-for-pixel. Adding pHYs
        # to a NEW PNG is not redrawing or resampling the protected original.
        if dpi is None:
            with target.open('xb') as stream:
                original.save(stream,format='PNG',dpi=(300,300))
        else:
            shutil.copyfile(source,target)
        with Image.open(target) as result:
            result.load()
            assert result.size==original.size and result.tobytes()==original.tobytes()
            details=dict(size=list(result.size),dpi=list(result.info.get('dpi',[])),
                source_had_dpi=dpi is not None,pixels_identical=True,
                source_font='bitmap source; font cannot be identified reliably from pixels')
    (folder/(name+'.caption.txt')).write_text(caption+'\n',encoding='utf-8')
    _write(folder/(name+'.meta.json'),dict(kind='reused_image',source=str(source),source_sha256=_sha(source),
        output_sha256=_sha(target),caption=caption,**details))
    return str(target)


def make_figure_suite(*,data_paths: dict,out_dir: str) -> dict[str,str]:
    """Build the requested suite; missing experiments are explicitly recorded.

    data_paths supplies network_data (immutable NetworkData), source PNG paths,
    validated network_metrics_json, comparison_png and mode_summary_json. No
    graph loading or matching is hidden inside visualization.
    """
    from .coloring import _window,_bbox
    folder=Path(out_dir); folder.mkdir(parents=True,exist_ok=False)
    sources=data_paths
    result={}; inventory=[]; ledger=[]
    for number,key,name,caption in [
        (1,'algorithm_flow_png','paper_01_algorithm',
         '图1 FMM算法总体流程。复用调用者提供的图像；结构图不表示实测性能或准确率。'),
        (2,'architecture_png','paper_02_architecture',
         '图2 系统分层架构。复用调用者提供的图像；具体功能以当前程序为准。')]:
        path=_reuse(sources[key],folder,name,caption)
        result[f'figure_{number}']=path
        inventory.append(dict(number=number,status='reused',file=path,source=str(sources[key]),caption=caption))
    network=sources['network_data']
    geometry=json.loads(Path(sources['network_metrics_json']).read_text(encoding='utf-8'))
    font_setup()
    all_points=np.array([[n.x,n.y] for n in network.nodes.values()])
    bbox=(float(all_points[:,0].min()),float(all_points[:,1].min()),float(all_points[:,0].max()),float(all_points[:,1].max()))
    edges,total=_window(network,bbox,limit=20000)
    fig,ax=plt.subplots(figsize=(16/2.54,11.5/2.54))
    ax.add_collection(LineCollection([np.asarray(e.geometry.coords) for e in edges],colors='#9AA0A6',linewidths=.22))
    ax.set_xlim(bbox[0],bbox[2]); ax.set_ylim(bbox[1],bbox[3]); ax.set_aspect('equal')
    ax.set_xticks([]); ax.set_yticks([])
    for i,window in enumerate(sources.get('case_windows',[]),1):
        from matplotlib.patches import Rectangle
        x0,y0,x1,y1=window
        ax.add_patch(Rectangle((x0,y0),x1-x0,y1-y0,fill=False,edgecolor='#00A3F5',lw=1.1))
        ax.text(x0,y1,f'案例 {i}',fontsize=7,color='#0073AD')
    scale=scale_north(ax,bbox)
    ax.set_title('路网与实验案例窗口',fontsize=10)
    fig.text(.5,.04,f'{geometry["nodes"]:,} 节点 / {geometry["edges"]:,} 有向边 · 背景显示 {len(edges):,} 边',ha='center',fontsize=8)
    fig.subplots_adjust(left=.03,right=.97,bottom=.1,top=.91)
    caption=(f'图3 路网与实验窗口。原图{geometry["nodes"]}节点、{geometry["edges"]}有向边，'
             f'总长{geometry["total_length_m"]/1000:.3f}km；背景仅显示{len(edges)}/{total}条有向边'
             f'，未改变算法图。EPSG:{network.srid} 米制；来源由调用者提供。')
    fig._paper_metadata=dict(kind='city_network',nodes=geometry['nodes'],edges=geometry['edges'],
        total_length_m=geometry['total_length_m'],displayed_edges=len(edges),viewport_edges=total,
        bbox=list(bbox),scale_bars_m=[scale],source=str(sources['network_metrics_json']))
    paths=export_paper_figure(fig,'paper_03_network',out_dir=str(folder),caption=caption)
    plt.close(fig); result['figure_3']=paths[0]
    inventory.append(dict(number=3,status='generated',file=paths[0],source=str(sources['network_metrics_json']),caption=caption))
    for field in ('nodes','edges','total_length_m'):
        ledger.append(dict(figure=3,field=field,value=geometry[field],source=str(sources['network_metrics_json']),pointer=field))
    comparison=Path(sources['comparison_png'])
    original_caption=comparison.with_suffix('.caption.txt').read_text(encoding='utf-8').strip()
    caption='图4 '+original_caption+'复用已有匹配，不代表新性能实验。'
    result['figure_4']=_reuse(comparison,folder,'paper_04_comparison',caption)
    inventory.append(dict(number=4,status='reused',file=result['figure_4'],source=str(comparison),caption=caption))
    cs_path=Path(sources['cs_bench_json'])
    missing=[]
    if not cs_path.is_file():
        missing.append(dict(number=5,reason='数据缺失，无法生成：W9-T4 cs_bench.json不存在；不以W11候选时间或示意数据替代',expected=str(cs_path)))
        inventory.append(dict(number=5,status='missing',file=None,source=str(cs_path),caption=None))
    else:
        raise ValueError('W9-T4 file now exists; review its real schema before producing figure5')
    mode_path=Path(sources['mode_summary_json'])
    summary=json.loads(mode_path.read_text(encoding='utf-8'))
    cells=sorted(summary['cells'],key=lambda c:c['mode'])
    if [c['mode'] for c in cells]!=['M1','M2','M3','M4']:
        raise ValueError('Four comparable modes required')
    for c in cells:
        assert c['delta_m']==3000 and c['points']==10000 and len(c['online_s']['raw'])==3
        assert abs(float(np.median(c['online_s']['raw']))-c['online_s']['median'])<1e-9
        assert abs(float(np.std(c['online_s']['raw'],ddof=1))-c['online_s']['std_sample'])<1e-9
    values=[c['online_s']['median'] for c in cells]
    stds=[c['online_s']['std_sample'] for c in cells]
    completion=[c['completion_rate']['median']*100 for c in cells]
    speed=values[3]/values[2]
    fig,axes=plt.subplots(1,2,figsize=(16/2.54,10/2.54))
    colors=['#00A3F5','#319B62','#9A38D7','#485368']
    x=np.arange(4)
    axes[0].bar(x,values,yerr=stds,color=colors,capsize=3,width=.62)
    axes[1].bar(x,completion,color=colors,width=.62)
    for ax in axes:
        ax.set_xticks(x,['M1','M2','M3','M4']); ax.tick_params(labelsize=7); ax.spines[['right','top']].set_visible(False)
        ax.set_axisbelow(True); ax.grid(axis='y',alpha=.15)
    axes[0].set_ylabel('在线耗时（s）',fontsize=8); axes[0].set_ylim(0,max(v+s for v,s in zip(values,stds))*1.2)
    axes[1].set_ylabel('轨迹完成率（%）',fontsize=8); axes[1].set_ylim(0,115)
    for i,value in enumerate(values):
        axes[0].text(i,value+stds[i]+max(values)*.025,f'{value:.3f}',ha='center',fontsize=6.5)
    for i,value in enumerate(completion):
        axes[1].text(i,value+2,f'{value:.2f}',ha='center',fontsize=6.5)
    fig.suptitle('真实数据：四模式在线耗时与完成率',fontsize=10,y=.97)
    fig.text(.5,.88,f'10,000 GPS点 / Δ=3,000 m / 3次测量；M3相对M4全输入在线倍数 {speed:.3f}',ha='center',fontsize=7.5)
    fig.text(.5,.025,'误差线：样本标准差。完成率不同，倍数包含失败影响，不能当无损提速或准确率。',ha='center',fontsize=6.5)
    fig.subplots_adjust(left=.10,right=.98,bottom=.16,top=.76,wspace=.5)
    caption=(f'图6 四模式对照：真实10000点、Δ3000m、各3次原始测量，柱为在线墙钟中位数，误差线为样本标准差。'
        f'M3/M4分别{values[2]:.6f}/{values[3]:.6f}s，全输入倍数{speed:.6f}；轨迹完成率分别'
        f'{completion[2]:.6f}%/{completion[3]:.6f}%，不能当准确率或无损提速。加载/预计算/输出不含在在线段，未与追加补测拼接。'
        f'来源：{summary["source_json"]}；单机Windows项目Python、k8/r300m/σ100m/log_sum，原实验线程控制见该JSON。')
    fig._paper_metadata=dict(kind='four_modes',source=str(mode_path),source_json=summary['source_json'],
        online_medians_s=values,online_sample_std_s=stds,completion_percent=completion,
        speedup_all_inputs=speed,repeats=3,delta_m=3000,points=10000,
        axis_ticks=[ax.get_yticks().tolist() for ax in axes])
    paths=export_paper_figure(fig,'paper_06_modes',out_dir=str(folder),caption=caption)
    plt.close(fig); result['figure_6']=paths[0]
    inventory.append(dict(number=6,status='generated',file=paths[0],source=str(mode_path),caption=caption))
    for i,c in enumerate(cells):
        for field,value,pointer in [('online_median_s',values[i],f'cells.{i}.online_s.median'),
                ('online_sample_std_s',stds[i],f'cells.{i}.online_s.std_sample'),
                ('completion_fraction',completion[i]/100,f'cells.{i}.completion_rate.median')]:
            ledger.append(dict(figure=6,mode=c['mode'],field=field,value=value,source=str(mode_path),pointer=pointer,
                original_pointer=f'cells.{c["source_cell_index"]}.'+pointer.split('.',2)[2]))
    _write(folder/'inventory.json',inventory)
    _write(folder/'numeric_ledger.json',ledger)
    _write(folder/'missing_figures.json',missing)
    return result
