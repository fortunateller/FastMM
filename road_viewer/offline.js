/* Local response adapter for the same Canvas. No network fallback is allowed. */
(() => {
  const b=window.__offlineBundle, run=b.run;
  const reply=(data,status=200)=>Promise.resolve(new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}}));
  window.fetch=(input,options={})=>{
    if(options.signal?.aborted)return Promise.reject(new DOMException('Aborted','AbortError'));
    const u=new URL(typeof input==='string'?input:input.url,'https://offline.invalid');
    if(u.origin!=='https://offline.invalid')return Promise.reject(new Error('局部离线包不允许联网读取'));
    if(u.pathname==='/api/meta')return reply(b.meta);
    if(u.pathname==='/api/matches')return reply({runs:[run]});
    if(u.pathname==='/api/roads'){
      const box=u.searchParams.get('bbox').split(',').map(Number),zoom=Number(u.searchParams.get('zoom'));
      const origin=b.meta.origin;
      const groups=b.roads.groups.map((lines,i)=>zoom<b.meta.categories[i].minZoom?[]:lines.filter(line=>{
        let loX=Infinity,loY=Infinity,hiX=-Infinity,hiY=-Infinity;
        for(let j=0;j<line.length;j+=2){loX=Math.min(loX,line[j]+origin[0]);hiX=Math.max(hiX,line[j]+origin[0]);loY=Math.min(loY,line[j+1]+origin[1]);hiY=Math.max(hiY,line[j+1]+origin[1]);}
        return hiX>=box[0]&&hiY>=box[1]&&loX<=box[2]&&loY<=box[3];
      }));
      const count=groups.reduce((n,a)=>n+a.length,0);
      return reply({groups,bbox:box,zoom,count,display:{...b.roads.display,displayedEdges:count,offlinePackage:true}});
    }
    const prefix=`/api/matches/${run.runId}/`;
    if(u.pathname.startsWith(prefix)){
      const id=decodeURIComponent(u.pathname.slice(prefix.length));
      if(id==='trajectories'){
        let entries=b.manifest.trajectories;
        const status=u.searchParams.get('status')||'all';
        if(status!=='all')entries=entries.filter(r=>r.matched===(status==='matched'));
        for(const [param,key] of [['region','region'],['road_type','roadType'],['interval','intervalBand'],['error_band','errorBand']]){
          const value=u.searchParams.get(param)||'all';if(value!=='all')entries=entries.filter(r=>r[key]===value);
        }
        const page=Number(u.searchParams.get('page')||1),size=Number(u.searchParams.get('page_size')||20);
        const filterOptions=Object.fromEntries(['region','roadType','intervalBand','errorBand'].map(key=>[key,[...new Set(b.manifest.trajectories.map(r=>r[key]||'unknown'))].sort()]));
        return reply({trajectories:entries.slice((page-1)*size,page*size),page,pageSize:size,total:entries.length,totalPages:Math.max(1,Math.ceil(entries.length/size)),scope:b.manifest.scope,filterOptions});
      }
      if(b.payloads[id])return reply({...b.payloads[id],runId:run.runId});
    }
    return reply({error:'该资源不在局部离线包中'},404);
  };
})();
