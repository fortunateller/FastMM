"""Package the incumbent Canvas as a single, bounded, offline HTML.

The application supplies validated viewer-v1 payloads and display-only roads.
No matcher, graph parser, remote tile service or second renderer is used here.
"""
import base64
import hashlib
import json
from pathlib import Path


def export_colored_html(bundle: dict, *, viewer_dir, out_path) -> str:
    """Inline existing assets and local responses; return the provenance caption."""
    source=Path(viewer_dir); target=Path(out_path)
    if target.exists():
        raise FileExistsError(target)
    if not bundle.get('payloads') or not bundle['meta'].get('offlinePackage'):
        raise ValueError('Explicit local package metadata and payloads required')
    for payload in bundle['payloads'].values():
        if payload['networkSha256']!=bundle['meta']['sourceSha256']:
            raise ValueError('Background fingerprint differs')
        if payload['matched'] and not payload.get('pathSegments'):
            raise ValueError('Complete colored road occurrences required')
    def data_module(text):
        return 'data:text/javascript;base64,'+base64.b64encode(text.encode('utf-8')).decode('ascii')
    extensions=data_module((source/'extensions.js').read_text(encoding='utf-8'))
    matching=data_module((source/'matching.js').read_text(encoding='utf-8'))
    script=(source/'map.js').read_text(encoding='utf-8').replace('"./extensions.js"',json.dumps(extensions)).replace('"./matching.js"',json.dumps(matching))
    encoded=json.dumps(bundle,ensure_ascii=False,separators=(',',':'),allow_nan=False).replace('<','\\u003c')
    html=(source/'index.html').read_text(encoding='utf-8')
    html=html.replace('<link rel="stylesheet" href="/styles.css">','<style>'+(source/'styles.css').read_text(encoding='utf-8')+'</style>')
    shim=(source/'offline.js').read_text(encoding='utf-8')
    html=html.replace('<script type="module" src="/map.js"></script>',
        '<script>window.__offlineBundle='+encoded+';</script>\n<script>'+shim+'</script>\n<script type="module" src="'+data_module(script)+'"></script>')
    caption=('局部离线着色地图；封装既有Canvas，不依赖服务器或网络。包内'+str(len(bundle['payloads']))+
        '个轨迹段，背景'+str(bundle['roads']['count'])+'条显示边；原始路网规模为'+str(bundle['meta']['edgeCount'])+
        '条有向边。包外无背景；按eid同色，点击或键盘选择可查长度、路径位置、观测偏移及轨迹ID。完成率不是准确率。')
    if len(html.encode('utf-8'))>20*1024**2:
        raise ValueError('Offline package exceeds 20 MiB; choose a smaller ROI')
    target.parent.mkdir(parents=True,exist_ok=True)
    with target.open('x',encoding='utf-8') as stream:
        stream.write(html)
    target.with_suffix('.caption.txt').write_text(caption+'\n',encoding='utf-8')
    metadata=dict(kind='standalone_canvas',caption=caption,bytes=target.stat().st_size,
        sha256=hashlib.sha256(target.read_bytes()).hexdigest(),viewport='responsive; QA desktop 1440x1000, mobile 390x844',
        dpi='not applicable to interactive HTML',font='Segoe UI / Microsoft YaHei (installed browser font)',
        packaged_edges=bundle['roads']['count'],full_edges=bundle['meta']['edgeCount'],
        bounds_mercator=bundle['roads']['bbox'],trajectories=list(bundle['payloads']),
        graphVersion=bundle['manifest']['graphVersion'],networkSha256=bundle['manifest']['networkSha256'],
        assets={name:hashlib.sha256((source/name).read_bytes()).hexdigest() for name in
            ('index.html','styles.css','extensions.js','matching.js','map.js','offline.js')})
    target.with_suffix('.meta.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('Offline HTML:',target,'bytes:',target.stat().st_size,'font:',metadata['font'],flush=True)
    return caption
