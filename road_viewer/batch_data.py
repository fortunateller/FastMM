"""Bounded read-only viewer-batch-v1 file bridge; imports no matcher modules."""
from collections import OrderedDict
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import re
import threading

MAX_PAYLOAD_BYTES = 2*1024**2
MAX_MANIFEST_BYTES = 10*1024**2
MAX_PAGE_SIZE = 100
MAX_PAGE_BYTES = 256*1024
MAX_CACHE_ITEMS = 8
ALIGNED = ('projectedCoordinates','pointEdgeIds','errorsM','timestamps','sourceLines','sourceFiles')


def read_json(path, limit):
    with Path(path).open('rb') as stream:
        raw = stream.read(limit+1)
    if len(raw)>limit:
        raise ValueError('结果超出显示预算，请选取更短轨迹。')
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def validate_payload(data):
    if data.get('apiVersion')!=1 or data.get('crs')!='EPSG:4326':
        raise ValueError('需要明确的 viewer-v1 / WGS84 / 米制来源。')
    from pyproj import CRS
    try:
        crs = CRS.from_user_input(data['metricCrs'])
    except Exception as error:
        raise ValueError('匹配结果的 metricCrs 无效。') from error
    if (not crs.is_projected or crs.to_epsg() is None or len(crs.axis_info)<2 or
            any(axis.unit_conversion_factor!=1 for axis in crs.axis_info[:2])):
        raise ValueError('匹配坐标系必须是以米为单位的 EPSG 投影。')
    gps = data['gpsCoordinates']
    n = len(gps)
    if not 2<=n<=500 or any(len(data[name])!=n for name in ALIGNED):
        raise ValueError('观测、投影、来源或时间数组未对齐（每段最多500点）。')
    def coordinate(c):
        if (not isinstance(c,list) or len(c)!=2 or any(isinstance(v,bool) or not isinstance(v,(int,float)) or
            not math.isfinite(v) for v in c) or not -180<=c[0]<=180 or not -85<=c[1]<=85):
            raise ValueError('需要有效WGS84经度、纬度，禁止直接使用米制坐标。')
    for c in gps+data['matchedCoordinates']+[c for c in data['projectedCoordinates'] if c is not None]:
        coordinate(c)
    if len(data['matchedCoordinates'])>20000:
        raise ValueError('匹配几何超过显示预算。')
    for value in data['pointEdgeIds']+data['pathEdgeIds']:
        if value is not None and (type(value) is not int or abs(value)>2**53-1):
            raise ValueError('边ID须为JS安全整数。')
    stamps = data['timestamps']
    if any(stamp is None for stamp in stamps) and not all(stamp is None for stamp in stamps):
        raise ValueError('UTC 时间必须全部提供或全部为空。')
    parsed = []
    for stamp in stamps:
        if stamp is not None:
            stamp = dt.datetime.fromisoformat(stamp.replace('Z','+00:00'))
            if stamp.utcoffset()!=dt.timedelta(0):
                raise ValueError('时间必须为显式UTC。')
            parsed.append(stamp)
    if any(a>b for a,b in zip(parsed,parsed[1:])):
        raise ValueError('观测时间不能倒退。')
    elapsed = data.get('elapsedSeconds', [None]*n)
    if len(elapsed)!=n or (any(v is None for v in elapsed) and not all(v is None for v in elapsed)):
        raise ValueError('相对时间必须逐点对齐并全部提供或全部为空。')
    has_elapsed = elapsed[0] is not None
    if has_elapsed and (any(type(v) not in (int,float) or not math.isfinite(v) for v in elapsed) or
                        elapsed[0]!=0 or any(a>b for a,b in zip(elapsed,elapsed[1:]))):
        raise ValueError('相对时间须从0开始且不能倒退。')
    time_kind = data.get('timeKind', 'utc' if parsed else 'relative' if has_elapsed else 'unknown')
    if time_kind != ('utc' if parsed else 'relative' if has_elapsed else 'unknown'):
        raise ValueError('时间类型与时间数据不一致。')
    if parsed and has_elapsed and any(abs((t-parsed[0]).total_seconds()-v)>1e-6 for t,v in zip(parsed,elapsed)):
        raise ValueError('UTC 时间与相对时间不一致。')
    synthetic = data.get('synthetic')
    if type(synthetic) is not bool or type(data['matched']) is not bool:
        raise ValueError('需要明确的成功/合成标记。')
    records = data.get('sourceRecords', [None]*n)
    positions = data.get('sourcePointIndices', [None]*n)
    if len(records)!=n or len(positions)!=n:
        raise ValueError('来源记录和点索引必须逐点对齐。')
    for name,line,record,position in zip(data['sourceFiles'],data['sourceLines'],records,positions):
        if not isinstance(name,str) or not name:
            raise ValueError('缺少源文件。')
        for value,minimum in ((line,1),(record,0),(position,0)):
            if value is not None and (type(value) is not int or value<minimum):
                raise ValueError('来源行号或记录索引无效。')
        if not synthetic and line is None and record is None:
            raise ValueError('真实观测需要源文件行号或记录索引。')
    if data['matched']:
        if (data['reason'] or not data['pathEdgeIds'] or len(data['matchedCoordinates'])<2 or
            any(v is None for key in ('pointEdgeIds','projectedCoordinates','errorsM') for v in data[key])):
            raise ValueError('成功结果缺少完整路径或逐点投影。')
        from pyproj import Transformer
        from shapely.geometry import LineString
        transform = Transformer.from_crs(4326,crs,always_xy=True)
        errors = []
        for gps_point,foot,error in zip(gps,data['projectedCoordinates'],data['errorsM']):
            a,b = transform.transform(*gps_point),transform.transform(*foot)
            actual = math.hypot(a[0]-b[0],a[1]-b[1]); errors.append(actual)
            if type(error) not in (int,float) or not math.isfinite(error) or abs(error-actual)>.001:
                raise ValueError('投影误差与GPS/足点不一致。')
        xy = [transform.transform(*c) for c in data['matchedCoordinates']]
        if abs(LineString(xy).length-data['summary']['lengthM'])>.01:
            raise ValueError('完整匹配几何长度不一致。')
        if abs(sum(errors)/n-data['summary']['meanErrorM'])>.001 or abs(max(errors)-data['summary']['maxErrorM'])>.001:
            raise ValueError('误差统计与逐点数据不一致。')
    elif (not data['reason'] or data['matchedCoordinates'] or data['pathEdgeIds'] or
          any(v is not None for key in ('pointEdgeIds','projectedCoordinates','errorsM') for v in data[key])):
        raise ValueError('失败结果必须保留原因，不得伪造路径或未对齐投影。')
    summary = data['summary']
    duration = ((parsed[-1]-parsed[0]).total_seconds() if parsed else elapsed[-1] if has_elapsed else None)
    provided = summary.get('durationS')
    if (duration is None and provided is not None) or (duration is not None and
            (type(provided) not in (int,float) or not math.isfinite(provided) or abs(provided-duration)>1e-6)):
        raise ValueError('轨迹时长与观测时间不一致。')
    segments=data.get('pathSegments')
    if segments is not None:
        if not isinstance(segments,list) or len(segments)!=len(data['pathEdgeIds']):
            raise ValueError('着色路段必须逐次对应完整cpath，不能合并重复边。')
        for i,segment in enumerate(segments):
            if (segment['eid']!=data['pathEdgeIds'][i] or segment['pathIndex']!=i or
                not re.fullmatch('#[0-9A-Fa-f]{6}',segment['color']) or
                not math.isfinite(segment['lengthM']) or segment['lengthM']<=0 or
                not 0<=segment['traversedLengthM']<=segment['lengthM']+1e-5 or
                len(segment['coordinates'])<2):
                raise ValueError('着色路段的ID、长度、索引或颜色无效。')
            for c in segment['coordinates']:
                coordinate(c)
            for point in segment['pointIndices']:
                if type(point) is not int or not 0<=point<n or data['pointEdgeIds'][point]!=segment['eid']:
                    raise ValueError('路段的观测索引未对齐。')
            expected=[data['errorsM'][j] for j in segment['pointIndices']]
            if (expected and (segment['meanOffsetM'] is None or abs(sum(expected)/len(expected)-segment['meanOffsetM'])>1e-6)) or (not expected and segment['meanOffsetM'] is not None):
                raise ValueError('路段偏移距离没有对应的观测来源。')
    diagnostics=data.get('candidateDiagnostics')
    if diagnostics is not None:
        if not isinstance(diagnostics,list) or len(diagnostics)!=n:
            raise ValueError('候选诊断必须与全部观测位置对齐。')
        from pyproj import Transformer
        transform=Transformer.from_crs(4326,crs,always_xy=True)
        for i,candidate in enumerate(diagnostics):
            if candidate is None:
                continue
            if (data['matched'] or candidate['pointIndex']!=i or candidate['graphVersion']!=data['graphVersion'] or
                type(candidate['eid']) is not int or abs(candidate['eid'])>2**53-1 or candidate['offsetM']<0):
                raise ValueError('候选诊断状态、ID或图版本无效。')
            coordinate(candidate['coordinate'])
            a,b=transform.transform(*gps[i]),transform.transform(*candidate['coordinate'])
            if not math.isfinite(candidate['distanceM']) or abs(math.hypot(a[0]-b[0],a[1]-b[1])-candidate['distanceM'])>.001:
                raise ValueError('候选诊断偏移与观测坐标不一致。')
    if not data['matched'] and any(summary[name] is not None for name in ('lengthM','meanErrorM','maxErrorM')):
        raise ValueError('失败结果的路长与投影误差指标必须为空。')
    if (summary['pointCount']!=n or summary['edgeCount']!=len(data['pathEdgeIds']) or
        summary['completionRatio']!=(1. if data['matched'] else 0.) or
        summary['completedPointCount']!=(n if data['matched'] else 0) or summary.get('accuracy') is not None):
        raise ValueError('完成状态与统计不一致。')
    union = gps+data['matchedCoordinates']+[c for c in data['projectedCoordinates'] if c is not None]
    bounds = [min(c[0] for c in union),min(c[1] for c in union),max(c[0] for c in union),max(c[1] for c in union)]
    if len(data['bounds'])!=4 or any(abs(a-b)>1e-9 for a,b in zip(bounds,data['bounds'])):
        raise ValueError('视野范围未包含全部GPS、投影和道路几何。')
    return data


class BatchStore:
    def __init__(self):
        self.cache = OrderedDict()
        self.manifests = OrderedDict()
        self.lock = threading.RLock()

    def manifest(self,path):
        path = Path(path)
        data,digest = read_json(path/'viewer_manifest.json',MAX_MANIFEST_BYTES)
        with self.lock:
            cached = self.manifests.get(path)
            if cached and cached[0]==digest:
                self.manifests.move_to_end(path)
                return cached[1]
        if data.get('schema')!='viewer-batch-v1' or data.get('crs')!='EPSG:4326':
            raise ValueError('批量结果schema/CRS不一致。')
        entries = data['trajectories']
        if not isinstance(entries,list) or not 1<=len(entries)<=50000:
            raise ValueError('批量目录必须包含1–50000条受控轨迹元数据。')
        if not re.fullmatch('[a-f0-9]{64}',data['networkSha256']) or not re.fullmatch('[a-f0-9]{64}',data['graphVersion']):
            raise ValueError('批量结果缺少背景/算法图来源指纹。')
        ids=set()
        for item in entries:
            tid=item['trajectoryId']
            if (not isinstance(tid,str) or not re.fullmatch('[A-Za-z0-9_-]+',tid) or tid in ids or
                    type(item['matched']) is not bool or type(item['synthetic']) is not bool or
                    not 2<=item['pointCount']<=500 or not re.fullmatch('[a-f0-9]{64}',item['sha256']) or
                    item['file']!='trajectories/'+tid+'/payload.json'):
                raise ValueError('批量索引ID、状态、来源或文件路径无效。')
            ids.add(tid)
        with self.lock:
            self.manifests[path]=(digest,data)
            self.manifests.move_to_end(path)
            while len(self.manifests)>2:
                self.manifests.popitem(last=False)
        return data

    def list_page(self,path,*,page=1,page_size=20,status='all',region='all',road_type='all',interval='all',error_band='all'):
        if type(page) is not int or page<1 or type(page_size) is not int or not 1<=page_size<=MAX_PAGE_SIZE:
            raise ValueError('页码须>=1，每页1–100段。')
        if status not in {'all','matched','failed'}:
            raise ValueError('状态筛选须为all/matched/failed。')
        manifest = self.manifest(path)
        entries = [r for r in manifest['trajectories'] if status=='all' or r['matched']==(status=='matched')]
        for field,value in [('region',region),('roadType',road_type),('intervalBand',interval),('errorBand',error_band)]:
            if value!='all':
                allowed={r.get(field,'unknown') for r in manifest['trajectories']}
                if value not in allowed:
                    raise ValueError('未知的代表片段筛选条件：'+field)
                entries=[r for r in entries if r.get(field,'unknown')==value]
        public = ('trajectoryId','originalTrajectoryId','dataset','synthetic','matched','reason','pointCount','vehicleId','firstTime')
        start = (page-1)*page_size
        response = dict(trajectories=[{k:r[k] for k in public if k in r} for r in entries[start:start+page_size]],
            page=page,pageSize=page_size,total=len(entries),status=status,
            totalPages=max(1,math.ceil(len(entries)/page_size)),scope=manifest['scope'])
        if manifest.get('features',{}).get('caseFilters'):
            response['filterOptions']={field:sorted({r.get(field,'unknown') for r in manifest['trajectories']})
                                      for field in ('region','roadType','intervalBand','errorBand')}
        if len(json.dumps(response,ensure_ascii=False,separators=(',',':')).encode('utf-8'))>MAX_PAGE_BYTES:
            raise ValueError('分页元数据超出256KiB预算，请缩小每页段数。')
        return response

    def get(self,path,trajectory_id):
        manifest = self.manifest(path)
        item = next((r for r in manifest['trajectories'] if r['trajectoryId']==trajectory_id),None)
        if item is None:
            raise FileNotFoundError('该批量结果没有这条轨迹。')
        target = (Path(path)/item['file']).resolve()
        if not target.is_relative_to(Path(path).resolve()):
            raise ValueError('结果文件不得越过本次实验目录。')
        data,digest = read_json(target,MAX_PAYLOAD_BYTES)
        if digest!=item['sha256']:
            raise ValueError('轨迹结果校验和不匹配，请重新导出完整数据包。')
        key=(str(target),digest,manifest['graphVersion'],manifest['networkSha256'])
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
        if (data.get('trajectoryId')!=trajectory_id or data.get('graphVersion')!=manifest['graphVersion'] or
            data.get('networkSha256')!=manifest['networkSha256'] or data.get('matched')!=item['matched'] or
            data.get('synthetic')!=item['synthetic'] or data.get('reason')!=item['reason'] or
            len(data['gpsCoordinates'])!=item['pointCount']):
            raise ValueError('批量索引、轨迹或图版本不一致。')
        validate_payload(data)
        data={**data,'runId':Path(path).name}
        with self.lock:
            self.cache[key]=data
            self.cache.move_to_end(key)
            while len(self.cache)>MAX_CACHE_ITEMS:
                self.cache.popitem(last=False)
        return data
