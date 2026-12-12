"""Write the existing viewer-batch-v1 layout from ordinary matching results."""
import hashlib
import json
import re
from pathlib import Path

from ..viz.overlay import to_viewer_v1


class ViewerBatchWriter:
    """Publish the manifest last, so interrupted runs are never listed as complete."""
    def __init__(self, path, network, *, title='Map matching results', parameters=None):
        self.path = Path(path)
        if not re.fullmatch(r'[A-Za-z0-9_-]+',self.path.name):
            raise ValueError('Viewer run directory name must use letters, digits, underscores or hyphens')
        self.path.mkdir(parents=True, exist_ok=False)
        self.network = network
        self.title = title
        self.parameters = parameters or {}
        self.entries = []
        self.ids = set()
        self.finished = False

    def add(self, trajectory, result):
        if self.finished: raise ValueError('Viewer batch has already been published')
        if len(self.entries) >= 50000 or trajectory.trajectory_id in self.ids:
            raise ValueError('A viewer batch needs unique IDs and at most 50000 trajectories')
        payload = dict(to_viewer_v1(trajectory, result, self.network))
        payload['parameters'] = self.parameters
        tid = payload['trajectoryId']
        relative = f'trajectories/{tid}/payload.json'
        target = self.path/relative
        target.parent.mkdir(parents=True, exist_ok=False)
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
        if len(raw) > 2*1024**2:
            raise ValueError('Viewer payload exceeds 2 MiB')
        target.write_bytes(raw)
        self.entries.append(dict(trajectoryId=tid, originalTrajectoryId=tid,
            dataset=trajectory.dataset, vehicleId=trajectory.vehicle_id, synthetic=trajectory.synthetic,
            matched=result.matched, reason=result.reason, pointCount=len(trajectory.xy),
            firstTime=payload['timestamps'][0], file=relative, sha256=hashlib.sha256(raw).hexdigest()))
        self.ids.add(trajectory.trajectory_id)

    def finish(self):
        if not self.entries:
            raise ValueError('Cannot publish an empty viewer batch')
        manifest = dict(schema='viewer-batch-v1', crs='EPSG:4326', title=self.title,
            networkSha256=self.network.manifest.graph_version, graphVersion=self.network.manifest.graph_version,
            scope='All selected input trajectories; each display segment contains 2–500 observations.',
            trajectories=self.entries)
        raw = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False).encode()
        if len(raw) > 10*1024**2:
            raise ValueError('Viewer manifest exceeds 10 MiB')
        with (self.path/'viewer_manifest.json').open('xb') as stream: stream.write(raw)
        self.finished = True
        return self.path/'viewer_manifest.json'
