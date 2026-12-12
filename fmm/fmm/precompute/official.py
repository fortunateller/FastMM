"""Bounded official Boost import via a separate, explicit-wire C++ decoder.

No raw archive mmap. Source blocks are translated using original Network order,
canonical external IDs and CSR bridge permutations, then sorted locally. Two
decoder passes (counts, blocks) pre-size columns without a full-table temp copy.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import struct
import subprocess
import time

import numpy as np

from ..errors import IntegrityError
from ..network.graph_builder import CSRGraph
from .ubodt import (DTYPES, UBBlock, manifest_for, publish_manifest, file_sha,
                    ResourceBudgetError)

WIRE_DTYPE = np.dtype([('target','<u4'),('next_n','<u4'),('prev_n','<u4'),
                       ('next_e','<u4'),('distance','<f8')])


def decoder_env(cygwin_bin):
    env = os.environ.copy()
    env['PATH'] = str(cygwin_bin)+os.pathsep+env.get('PATH','')
    return env


def _command(decoder,mode,archive,graph,delta):
    # Cygwin uses POSIX paths for file arguments; executable launched by Windows.
    absolute = str(Path(archive).resolve()).replace('\\','/')
    if len(absolute)>2 and absolute[1]==':':
        absolute='/cygdrive/'+absolute[0].lower()+absolute[2:]
    return [str(Path(decoder).absolute()),mode,absolute,str(graph.n_nodes),str(graph.edge_count),str(delta)]


def official_counts(decoder,archive,graph,delta,*,cygwin_bin,log):
    with Path(log).open('xb') as errors:
        result=subprocess.run(_command(decoder,'counts',archive,graph,delta),env=decoder_env(cygwin_bin),
                              stdout=subprocess.PIPE,stderr=errors,check=True)
    if len(result.stdout)!=graph.n_nodes*8: raise IntegrityError('decoder count wire length mismatch')
    return np.frombuffer(result.stdout,dtype='<u8').copy()


def official_blocks(decoder,archive,graph,delta,*,cygwin_bin,log,buffer_bytes=16*1024**2):
    """Yield official-index wire blocks; no graph or archive struct reinterpretation."""
    with Path(log).open('xb') as errors:
        process=subprocess.Popen(_command(decoder,'blocks',archive,graph,delta),env=decoder_env(cygwin_bin),
                                 stdout=subprocess.PIPE,stderr=errors)
        def exact(n):
            # BufferedReader.read(n) blocks until requested length or EOF.
            data=process.stdout.read(n)
            if len(data)!=n: raise IntegrityError('truncated decoder output; see decoder stderr log')
            return data
        total=0
        try:
            while True:
                s,n=struct.unpack('<IQ',exact(12))
                if s==2**32-1:
                    if n!=total: raise IntegrityError('decoder selected count mismatch')
                    break
                if n*24>buffer_bytes: raise ResourceBudgetError('official source exceeds buffer budget')
                rows=np.frombuffer(exact(n*24),dtype=WIRE_DTYPE)
                total+=n
                yield int(s),rows
            if process.stdout.read(1): raise IntegrityError('decoder trailing wire bytes')
            if process.wait()!=0: raise IntegrityError('decoder exited with error')
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.terminate();process.wait()


def mappings(graph):
    """Full inverse bridges: official(first-seen) -> CSR, no osmid matching."""
    node=np.argsort(graph.node_network_indices).astype(np.uint32)
    edge=np.argsort(graph.edge_network_indices).astype(np.uint32)
    if not np.array_equal(graph.node_network_indices[node],np.arange(graph.n_nodes)):
        raise IntegrityError('node bridge inverse failed')
    if not np.array_equal(graph.edge_network_indices[edge],np.arange(graph.edge_count)):
        raise IntegrityError('edge bridge inverse failed')
    return node,edge


def translate_block(source,rows,node_map,edge_map):
    if source<0 or source>=len(node_map): raise IntegrityError('official source out of mapping')
    for key in ('target','next_n','prev_n'):
        if len(rows) and np.any(rows[key]>=len(node_map)): raise IntegrityError('official node out of mapping')
    if len(rows) and np.any(rows['next_e']>=len(edge_map)): raise IntegrityError('official edge out of mapping')
    target=node_map[rows['target']]
    order=np.argsort(target,kind='stable')
    return UBBlock(int(node_map[source]),target[order],node_map[rows['next_n'][order]],
                   node_map[rows['prev_n'][order]],edge_map[rows['next_e'][order]],rows['distance'][order].copy())


def import_official(archive,decoder,graph:CSRGraph,delta_m,out,*,cygwin_bin,
                     expected_archive_sha256,log_dir,buffer_bytes=16*1024**2,budget_check=None,
                     resume_incomplete=False):
    """Two-pass counted/scattered .npy import, independent of official source order.

    Full-file hash must match the preserved official provenance. For graph binding
    the caller must additionally verify original graph input hashes; each row's
    actual first edge is validated before completion. Existing source never edited.
    """
    from .ubodt import _validate_block
    archive,out,log_dir=Path(archive),Path(out),Path(log_dir)
    log_dir.mkdir(parents=True,exist_ok=True)
    started=time.perf_counter()
    actual_hash=file_sha(archive)
    if actual_hash!=expected_archive_sha256: raise IntegrityError('official archive provenance hash mismatch')
    hash_s=time.perf_counter()-started
    node_map,edge_map=mappings(graph)
    counts=official_counts(decoder,archive,graph,delta_m,cygwin_bin=cygwin_bin,log=log_dir/'counts.log')
    count_s=time.perf_counter()-started-hash_s
    canonical_counts=np.empty_like(counts);canonical_counts[node_map]=counts
    ptr=np.r_[np.uint64(0),np.cumsum(canonical_counts,dtype=np.uint64)]
    total=int(ptr[-1])
    if resume_incomplete:
        if not out.is_dir() or not (out/'INCOMPLETE').is_file() or (out/'manifest.json').exists():
            raise IntegrityError('resume allowed only for this unpublished incomplete table')
        expected_files={'INCOMPLETE','source_ptr.npy',*(k+'.npy' for k in DTYPES)}
        if {p.name for p in out.iterdir()} != expected_files:raise IntegrityError('unexpected partial-table inventory')
        if not np.array_equal(np.load(out/'source_ptr.npy',allow_pickle=False),ptr):
            raise IntegrityError('partial source pointers differ from recounted archive')
        columns={k:np.lib.format.open_memmap(out/(k+'.npy'),mode='r+') for k in DTYPES}
        for k,a in columns.items():
            if a.dtype!=np.dtype(DTYPES[k]) or a.shape!=(total,):raise IntegrityError('partial column layout differs')
        with (out/'INCOMPLETE').open('a',encoding='utf-8') as f:
            f.write('explicit same-task retry: recounted/revalidated source; rewrite every row; periodic flush policy\n')
    else:
        out.mkdir(parents=True,exist_ok=False)
        (out/'INCOMPLETE').write_text('two-pass official conversion in progress\n',encoding='utf-8')
        with (out/'source_ptr.npy').open('xb') as f: np.save(f,ptr,allow_pickle=False)
        columns={k:np.lib.format.open_memmap(out/(k+'.npy'),mode='w+',dtype=dtype,shape=(total,)) for k,dtype in DTYPES.items()}
    manifest=manifest_for(graph,delta_m,origin=dict(method='official_boost_stream_conversion',archive=str(archive),
        archive_sha256=actual_hash,decoder_wire='ubodt-le-source-blocks-1'))
    manifest.tie_rule='official_boost_original_pmap;distance_preserved;csr_remapped'
    manifest.record_count=total
    seen=np.zeros(graph.n_nodes,dtype=bool)
    scanned=0
    sources_done=0
    try:
        for original,rows in official_blocks(decoder,archive,graph,delta_m,cygwin_bin=cygwin_bin,
                                             log=log_dir/'blocks.log',buffer_bytes=buffer_bytes):
            if budget_check is not None: budget_check()
            b=translate_block(original,rows,node_map,edge_map)
            if seen[b.source]: raise IntegrityError('official source repeated')
            seen[b.source]=True
            sources_done+=1
            _validate_block(b,manifest)
            a,z=int(ptr[b.source]),int(ptr[b.source+1])
            if z-a!=len(b): raise IntegrityError('two-pass counts changed')
            if len(b) and (np.any(b.next_e<graph.index[b.source]) or np.any(b.next_e>=graph.index[b.source+1]) or
                           np.any(graph.targets[b.next_e]!=b.next_n)):
                raise IntegrityError('mapped first edge direction mismatch')
            for key in DTYPES: columns[key][a:z]=getattr(b,key)
            scanned+=len(b)
            # Releasing a working set alone does not flush dirty mapped pages.
            # Commit <=~1000 source blocks periodically so the system modified
            # page list cannot accumulate the full 15GB output in RAM.
            if sources_done%1000==0:
                for a in columns.values():a.flush()
                trim_mapped_pages(columns)
            if sources_done%10000==0:
                print(f'official converted sources={sources_done}, rows={scanned}/{total}',flush=True)
        if scanned!=total or np.any((canonical_counts>0)&~seen): raise IntegrityError('missing official sources/rows')
        for a in columns.values(): a.flush();a._mmap.close()
        columns.clear()
        conversion_s=time.perf_counter()-started-hash_s-count_s
        publish_manifest(out,manifest,graph=graph)
        return dict(rows=total,hash_s=hash_s,count_s=count_s,conversion_s=conversion_s,
                    publish_validation_s=time.perf_counter()-started-hash_s-count_s-conversion_s,
                    total_s=time.perf_counter()-started,archive_sha256=actual_hash)
    finally:
        for a in columns.values(): a.flush();a._mmap.close()


def trim_mapped_pages(columns=None):
    """Bound process mapped hot pages; does NOT clear the OS file cache."""
    if os.name=='nt':
        import ctypes
        ctypes.windll.kernel32.GetCurrentProcess.restype=ctypes.c_void_p
        ctypes.windll.psapi.EmptyWorkingSet.argtypes=[ctypes.c_void_p]
        ctypes.windll.psapi.EmptyWorkingSet(ctypes.windll.kernel32.GetCurrentProcess())
    elif columns:
        import mmap
        for a in columns.values():
            if isinstance(a,np.memmap) and hasattr(a._mmap,'madvise'):
                a._mmap.madvise(mmap.MADV_DONTNEED)
