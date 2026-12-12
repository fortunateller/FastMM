"""Optional browser checks. Install Playwright and a browser first."""
import dataclasses
import os
from pathlib import Path
import sys
import threading

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'fmm'), str(ROOT), str(ROOT/'road_viewer')]
playwright = pytest.importorskip('playwright.sync_api')
from fmm.io import load_config, read_network, read_trajectories, ViewerBatchWriter
from fmm.hmm.match import match_trajectory
from fmm.hmm.transition import RouteQueryStrategy
from fmm.spatial import build_edge_index
from server import RoadStore, Handler, LocalServer
from matching_data import MatchingStore


def test_saved_results_in_browser(tmp_path):
    config = load_config(ROOT/'examples/dataset.json')
    options = dict(metric_crs=config['metric_crs'], source_crs=config['network']['source_crs'], fields=config['network']['fields'])
    network = read_network(config['network']['edges'],**options)
    trajectories = read_trajectories(config['trajectories']['path'],source_crs=config['metric_crs'],
        metric_crs=config['metric_crs'],graph_version=network.manifest.graph_version,synthetic=True)
    results=[]
    with build_edge_index(network) as index:
        for t in trajectories:
            results.append(match_trajectory(t.xy,t.trajectory_id,network=network,index=index,
                strategy=RouteQueryStrategy('M4',network=network),sigma=10,radius=30))
    for kind in ['relative','unknown','utc']:
        writer = ViewerBatchWriter(tmp_path/kind,network,title=kind)
        for t,r in zip(trajectories,results):
            utc = np.array([1577836800000000,1577836803000000,1577836806000000]) if kind=='utc' else None
            elapsed = np.array([0.,3.,6.]) if kind=='relative' else None
            writer.add(dataclasses.replace(t,utc_us=utc,elapsed_s=elapsed),r)
        writer.finish()
    store = RoadStore(Path(config['network']['edges']),network_options=options,viewer_options={'title':'Example road network'})
    store.load()
    assert store.state=='ready'
    server=LocalServer(('127.0.0.1',0),Handler);server.store=store;server.matches=MatchingStore(tmp_path)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with playwright.sync_playwright() as p:
            browser=getattr(p,os.environ.get('FMM_TEST_BROWSER','chromium')).launch(headless=True)
            page=browser.new_page(viewport={'width':1280,'height':900})
            errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{server.server_port}')
            page.wait_for_selector('#match-details:not([hidden])')
            assert page.locator('#network-title').inner_text()=='Example road network'
            for kind in ['relative','unknown','utc']:
                page.select_option('#match-select',kind)
                page.wait_for_function('(kind) => window.roadViewer && document.querySelector("#match-caption").title === kind && !document.querySelector("#match-details").hidden',arg=kind)
                page.select_option('#trajectory-select','1')
                page.wait_for_function('window.roadViewer && document.querySelector("#match-outcome").hidden && !document.querySelector("#match-details").hidden')
                expected = {'relative':'起点后 0 秒','unknown':'未提供','utc':'2020-01-01T00:00:00Z'}[kind]
                assert page.locator('#point-time').inner_text()==expected
                page.select_option('#trajectory-select','2')
                page.wait_for_selector('#match-outcome:not([hidden])')
                assert '未完成匹配' in page.locator('#match-outcome').inner_text()
            page.set_viewport_size({'width':390,'height':844})
            page.locator('#match-fit').click()
            assert page.evaluate('Number.isFinite(window.roadViewer.zoom)')
            store.meta['sourceSha256']='0'*64
            page.reload()
            page.wait_for_function('document.querySelector("#match-message").textContent.includes("来源不一致")')
            assert not errors
            browser.close()
    finally:
        server.shutdown();server.server_close();store.worker.shutdown();thread.join()
