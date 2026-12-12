"""Stable external-eid colors, clipped road occurrences and scientific comparisons.

The planned build_overlay_map is not implemented: architecture requires the
existing Canvas. Enrichment is JSON-only; static figures use metric geometry.
"""
from collections import defaultdict
from numbers import Integral
import math
from pathlib import Path
import numpy as np
from matplotlib import pyplot as plt
from matplotlib.collections import LineCollection
from matplotlib.lines import Line2D
from mpl_toolkits.axes_grid1.inset_locator import inset_axes,mark_inset
from pyproj import Transformer
from shapely.geometry import box,Point
from shapely.ops import substring
from shapely import STRtree
from ..errors import SchemaError
from ..types import NetworkData
from .style import PROJECT_COLORS,font_setup,scale_north

_DISPLAY=None


def _hash(eid,seed):
    value=2166136261
    for byte in f'{seed}:{eid}'.encode('ascii'):
        value=((value^byte)*16777619)&0xffffffff
    return value


def assign_colors_by_edge(match_result, *, palette: str = 'tab20', seed: int = 42) -> dict[int,str]:
    if not isinstance(seed,Integral) or isinstance(seed,bool) or not 0<=seed<2**32:
        raise ValueError('seed must be a uint32 integer')
    if palette=='project':
        colors=PROJECT_COLORS
    else:
        from matplotlib import colormaps,colors as mpl_colors
        try:
            cmap=colormaps[palette]
        except KeyError as error:
            raise ValueError('Unknown palette') from error
        colors=tuple(mpl_colors.to_hex(cmap(i/max(1,cmap.N-1))) for i in range(cmap.N))
    result={}
    for eid in match_result.cpath:
        if not isinstance(eid,Integral) or isinstance(eid,bool) or abs(eid)>2**53-1:
            raise SchemaError('External JS-safe integer eid required')
        result[int(eid)]=colors[_hash(int(eid),int(seed))%len(colors)]
    return result


def road_occurrences(match_result,network):
    if not match_result.matched:
        if match_result.cpath or match_result.geometry is not None:
            raise SchemaError('Failed result must not carry a complete road path')
        return []
    path=match_result.cpath
    if not path or not match_result.opath:
        raise SchemaError('Complete path and endpoint projections required')
    rows=[]
    for i,eid in enumerate(path):
        if eid not in network.edges:
            raise SchemaError('Unknown external eid')
        edge=network.edges[eid]
        if i and network.edges[path[i-1]].target!=edge.source:
            raise SchemaError('Directed path discontinuity')
        start=match_result.opath[0].offset if i==0 else 0.
        end=match_result.opath[-1].offset if i==len(path)-1 else edge.length
        if not 0<=start<=end+1e-7 or end>edge.length+1e-7:
            raise SchemaError('Invalid directed clipping offsets')
        geometry=substring(edge.geometry,start,min(end,edge.length))
        xy=list(geometry.coords)
        if len(xy)==1:
            xy.append(xy[0])
        indices=[j for j,c in enumerate(match_result.opath) if c.eid==eid]
        errors=[float(match_result.opath[j].dist) for j in indices]
        rows.append(dict(eid=int(eid),pathIndex=i,xy=xy,lengthM=float(edge.length),
            traversedLengthM=float(geometry.length),pointIndices=indices,
            meanOffsetM=float(np.mean(errors)) if errors else None,highway=edge.highway or 'unknown'))
    return rows


def candidate_diagnostics(saved,xy,network):
    """Align only when saved candidate inventory proves observation positions."""
    count=len(xy); result=[None]*count
    opath=saved.get('opath',[])
    if not opath:
        return result
    inventory=saved.get('diag',{}).get('candidate_counts',[])
    if len(opath)==count:
        positions=list(range(count))
    elif len(inventory)==count and len(opath)==sum(n>0 for n in inventory):
        positions=[i for i,n in enumerate(inventory) if n>0]
    else:
        raise SchemaError('Partial candidate positions cannot be inferred from this saved result')
    transform=Transformer.from_crs(network.srid,4326,always_xy=True)
    for i,c in zip(positions,opath):
        edge=network.edges[int(c['eid'])]
        foot=edge.geometry.interpolate(float(c['offset']))
        actual=float(np.linalg.norm(np.asarray(xy[i])-[c['x'],c['y']]))
        if foot.distance(Point(c['x'],c['y']))>1e-5 or abs(actual-c['dist'])>1e-5:
            raise SchemaError('Diagnostic candidate geometry differs from source observation')
        result[i]=dict(pointIndex=i,eid=int(c['eid']),coordinate=list(transform.transform(c['x'],c['y'])),
            offsetM=float(c['offset']),distanceM=actual,graphVersion=network.manifest.graph_version)
    return result


def _window(network,bbox,limit=5000):
    global _DISPLAY
    cached=_DISPLAY
    if cached is None or cached[0] is not network:
        ids=tuple(network.edges)
        geometries=[network.edges[eid].geometry for eid in ids]
        cached=(network,ids,geometries,STRtree(geometries)); _DISPLAY=cached
    indices=list(map(int,cached[3].query(box(*bbox))))
    # Display-only preference and deterministic thinning. Never alter graph IDs.
    major={'motorway','motorway_link','trunk','trunk_link','primary','primary_link'}
    indices.sort(key=lambda i:(network.edges[cached[1][i]].highway not in major,cached[1][i]))
    if len(indices)>limit:
        indices=[indices[int(i*len(indices)/limit)] for i in range(limit)]
    return [network.edges[cached[1][i]] for i in indices],len(cached[3].query(box(*bbox)))


def _bbox(points,geometry=None):
    xy=np.asarray(points)
    if geometry is not None:
        xy=np.vstack([xy,np.asarray(geometry.coords)])
    low,high=xy.min(axis=0),xy.max(axis=0)
    side=max(float(np.max(high-low))*1.15,300.)
    mid=(low+high)/2
    return (float(mid[0]-side/2),float(mid[1]-side/2),float(mid[0]+side/2),float(mid[1]+side/2))


def _junction(network,result,edges,points):
    nodes={network.edges[e].source for e in result.cpath}|{network.edges[e].target for e in result.cpath}
    neighbors=defaultdict(set)
    # A display sample is not topology evidence. Inspect every original edge
    # incident to a selected-path node; parallel edges count one neighbor.
    for edge in network.edges.values():
        if edge.source!=edge.target:
            if edge.source in nodes:
                neighbors[edge.source].add(edge.target)
            if edge.target in nodes:
                neighbors[edge.target].add(edge.source)
    candidates=[nid for nid in nodes if len(neighbors[nid])>=3]
    if not candidates:
        return None,np.mean(points,axis=0)
    def score(nid):
        node=network.nodes[nid]
        return float(np.min(np.linalg.norm(np.asarray(points)-[node.x,node.y],axis=1)))
    nid=min(candidates,key=score); node=network.nodes[nid]
    return int(nid),np.array([node.x,node.y])


def _draw(ax,edges,gps,rows,colors,*,before=False):
    ax.add_collection(LineCollection([np.asarray(e.geometry.coords) for e in edges],colors='#9AA0A6',linewidths=.4,zorder=1))
    if len(gps):
        ax.plot(gps[:,0],gps[:,1],'.--',color='#F88825',lw=.65,ms=2.7,alpha=1 if before else .35,zorder=3)
    if not before:
        for row in rows:
            xy=np.asarray(row['xy'])
            ax.plot(xy[:,0],xy[:,1],color=colors[row['eid']],lw=1.55,zorder=4)
    ax.set_aspect('equal'); ax.set_xticks([]); ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_color('#CDD2D8'); spine.set_linewidth(.6)


def plot_before_after(gps_points: np.ndarray, match_result, network: NetworkData, *,
                      bbox: tuple[float,float,float,float]|None=None,title: str|None=None,
                      out_path: str='results/figures/before_after.png',dpi: int=300) -> str:
    """Write the figure and return its caption (image path is the out_path argument)."""
    from .export import export_paper_figure
    font_setup(); points=np.asarray(gps_points,dtype=float)
    if points.ndim!=2 or points.shape[1]!=2 or len(points)<2 or not np.isfinite(points).all():
        raise SchemaError('Finite metric GPS observations required')
    rows=road_occurrences(match_result,network)
    colors=assign_colors_by_edge(match_result,palette='project')
    extent=bbox or _bbox(points,match_result.geometry if match_result.matched else None)
    if len(extent)!=4 or not extent[0]<extent[2] or not extent[1]<extent[3]:
        raise ValueError('Invalid metric bbox')
    edges,total=_window(network,extent)
    figure=match_result.diag.get('figure',{})
    kind='SYNTHETIC' if figure.get('synthetic',False) else 'REAL'
    mean=float(np.mean([c.dist for c in match_result.opath])) if match_result.matched else None
    completion=100. if match_result.matched else 0.
    fig,axes=plt.subplots(1,2,figsize=(16/2.54,10.5/2.54))
    fig.subplots_adjust(left=.025,right=.985,bottom=.14,top=.79,wspace=.10)
    scales=[]
    for ax,before in zip(axes,[True,False]):
        _draw(ax,edges,points,rows,colors,before=before)
        ax.set_xlim(extent[0],extent[2]); ax.set_ylim(extent[1],extent[3])
        ax.set_title('匹配前：GPS 观测' if before else '匹配后：按 eid 着色',fontsize=8.5,pad=5)
        scales.append(scale_north(ax,extent))
    node,center=_junction(network,match_result,edges,points)
    detail=(float(center[0]-90),float(center[1]-90),float(center[0]+90),float(center[1]+90))
    local_edges,local_total=_window(network,detail)
    for ax,before in zip(axes,[True,False]):
        inset=inset_axes(ax,width='43%',height='43%',loc='upper right',borderpad=.65)
        _draw(inset,local_edges,points,rows,colors,before=before)
        inset.set_xlim(detail[0],detail[2]); inset.set_ylim(detail[1],detail[3])
        inset.set_title('路口放大' if node is not None else '局部细节',fontsize=6.5,pad=2)
        mark_inset(ax,inset,loc1=2,loc2=4,fc='none',ec='#485368',lw=.45)
    mean_text=f'{mean:.3f} m' if mean is not None else '未完成，不计算'
    fig.suptitle(title or f'{kind} 轨迹匹配前后对照',fontsize=10,y=.98)
    fig.text(.5,.88,f'{kind} · {len(points)} 点 · 完整匹配完成率 {completion:.1f}% · 平均偏移 {mean_text}',ha='center',fontsize=7.5)
    fig.legend(handles=[Line2D([0],[0],color='#9AA0A6',lw=1,label='背景路网'),
        Line2D([0],[0],color='#F88825',marker='.',lw=.7,label='原始 GPS'),
        Line2D([0],[0],color='#00A3F5',lw=1.6,label='道路路径（稳定 eid 配色）')],
        loc='lower center',bbox_to_anchor=(.5,.045),ncol=3,frameon=False,fontsize=6.5)
    fig.text(.5,.015,f'EPSG:{network.srid} 米制 · 完成率不是准确率',ha='center',fontsize=6.5,color='#485368')
    caption=(f'{kind}匹配前后对照：{len(points)}个观测，完整匹配完成率{completion:.1f}%，'
        f'平均偏移{mean_text}。背景显示{len(edges)}/{total}条视窗有向边；只裁剪显示副本，'
        '未裁剪算法图。路口窗口按共享拓扑节点与至少三个独立邻居选择；'
        '按eid和固定seed稳定配色，颜色可能重复；没有独立准确率真值。'
        f'来源：{figure.get("source_file","调用者提供的匹配结果") }；© OpenStreetMap contributors / ODbL。')
    fig._paper_metadata=dict(kind='before_after',source=figure,point_count=len(points),completion_percent=completion,
        mean_offset_m=mean,bbox=list(extent),inset_bbox=list(detail),junction_node_id=node,
        displayed_edges=len(edges),viewport_edges=total,scale_bars_m=scales,palette='project',seed=42,
        data_kind=kind,caption=caption)
    destination=Path(out_path)
    export_paper_figure(fig,destination.stem,out_dir=str(destination.parent),formats=('png',),dpi=dpi,caption=caption)
    plt.close(fig)
    return caption


def plot_matched_only(match_result,network,*,out_path,dpi=300) -> str:
    from .export import export_paper_figure
    if not match_result.matched:
        raise SchemaError('Matched-only figure requires a recovered complete path')
    font_setup(); rows=road_occurrences(match_result,network)
    colors=assign_colors_by_edge(match_result,palette='project')
    points=np.asarray(match_result.geometry.coords); extent=_bbox(points)
    edges,total=_window(network,extent)
    fig,ax=plt.subplots(figsize=(16/2.54,10/2.54))
    _draw(ax,edges,np.empty((0,2)),rows,colors)
    ax.set_xlim(extent[0],extent[2]); ax.set_ylim(extent[1],extent[3])
    scale=scale_north(ax,extent)
    ax.set_title('完整道路匹配路径：按 eid 稳定着色',fontsize=10)
    fig.subplots_adjust(left=.04,right=.96,bottom=.1,top=.91)
    source=match_result.diag.get('figure',{})
    caption=f'完整匹配路径，{len(rows)}次有向路段出现；背景显示{len(edges)}/{total}条视窗边。来源：{source.get("source_file","调用者提供的结果")}；© OpenStreetMap contributors / ODbL。'
    fig._paper_metadata=dict(kind='matched_only',source=source,bbox=list(extent),scale_bars_m=[scale],
        path_occurrences=len(rows),palette='project',seed=42)
    target=Path(out_path)
    export_paper_figure(fig,target.stem,out_dir=str(target.parent),formats=('png',),dpi=dpi,caption=caption)
    plt.close(fig)
    return caption
