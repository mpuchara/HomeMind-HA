// Opt-in bounded runtime trace controls for Diagnostics.
(()=>{
  if(window.__runtimeDebugUiInstalled)return;

  const root=()=>document.getElementById('runtimeDebugPanel');
  const ms=value=>value==null?'—':`${Number(value).toLocaleString(undefined,{maximumFractionDigits:1})} ms`;
  const escLocal=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fieldSummary=fields=>{
    const entries=Object.entries(fields||{}).slice(0,5);
    return entries.map(([k,v])=>`${escLocal(k)}=${escLocal(Array.isArray(v)?v.join(','):v)}`).join(' · ');
  };

  async function request(path,options={}){
    const response=await fetch(path,{
      cache:'no-store',
      headers:{'Accept':'application/json','Content-Type':'application/json'},
      ...options,
    });
    let body={};
    try{body=await response.json();}catch(_e){}
    if(!response.ok)throw Error(body.error||`HTTP ${response.status}`);
    return body;
  }

  function render(status={}){
    const node=root();if(!node)return;
    const dbg=status.runtime_debug||{};
    const metric=dbg.event_to_intent||status.telemetry?.metrics?.event_to_intent||{};
    const ingress=status.telemetry?.metrics?.ws_receive_to_decision||{};
    const enabled=Boolean(dbg.enabled);
    const active=Array.isArray(dbg.active)?dbg.active:[];
    const heavy=status.heavy_job||dbg.heavy_job||null;
    const evidence=(status.candidate_worker||dbg.candidate_worker)?.shadow_observations||{};
    const sqlite=status.sqlite||dbg.sqlite||{};
    const recovery=sqlite.storage_retention?.recovery||{};
    const budget=sqlite.storage_budget||{};
    const wal=sqlite.wal_checkpoint||{};
    const health=wal.write_health||{};
    const integrity=sqlite.integrity_health||{};
    const training=status.history?.training_process||{};
    const mib=value=>value==null||!Number.isFinite(Number(value))?'—':(Number(value)/1048576).toLocaleString(undefined,{maximumFractionDigits:2})+' MiB';
    const rate=value=>value==null?'—':mib(value)+' / h';
    const storageHealth=Object.keys(health).length||integrity.state?`
      <div class="history-timing"><b>Storage Health</b><span>RAM only · Linux I/O accounting, not physical SD wear</span></div>
      ${integrity.write_blocked?`<div class="notice" role="alert">Add-on persistence and Control paused. Correct, model publication and cleanup are unavailable.</div>`:''}
      <div class="history-grid runtime-debug-grid">
        <div><b>${escLocal(integrity.state||'—')}</b><span>SQLite integrity and write admission</span></div>
        <div><b>${mib(health.recent_write_bytes)}</b><span>runtime writes · up to 5 min · ${rate(health.recent_write_bytes_per_hour)}</span></div>
        <div><b>${mib(health.hour_write_bytes)}</b><span>runtime writes · up to 60 min · ${rate(health.hour_write_bytes_per_hour)}</span></div>
        <div><b>${mib(health.day_write_bytes)}</b><span>runtime writes · up to 24 h · ${Number(health.day_window_seconds||0).toFixed(0)} s coverage</span></div>
        <div><b>${mib(health.observed_write_bytes)}</b><span>observed writes since valid baseline</span></div>
        <div><b>${mib(wal.wal_bytes)}</b><span>WAL allocated · not bytes written</span></div>
        <div><b>${mib(training.write_bytes)}</b><span>training process · latest reported cumulative counter</span></div>
        <div><b>${ms(wal.mean_duration_ms)} / ${ms(wal.max_duration_ms)}</b><span>PASSIVE checkpoint · mean / max</span></div>
      </div>
      ${Object.keys(integrity.error_counts||{}).length?`<div class="history-meta">${escLocal(Object.entries(integrity.error_counts).map(([name,count])=>name+' '+count).join(' · '))}</div>`:''}
      <div class="history-meta"><span>${health.available&&!health.stale?'Sample age '+Number(health.sample_age_seconds??0).toFixed(0)+' s · '+Number(health.recent_window_seconds??0).toFixed(0)+' s recent coverage':'Write counter unavailable or stale; no rate inferred.'}</span>
      <span>Runtime accounting can include reaped children; active workers are not a complete separate total. Do not add these counters. Restart resets the observation window.</span></div>`:'';
    const audit=status.provenance_queue?.events?.audit_health||dbg.event_audit_health||(status.engine||dbg.engine)?.deferred_persistence?.provenance?.events?.audit_health||{};
    const corruptionNotice=audit.paused
      ?`<div class="notice" role="alert">SQLite reports database corruption. Raw event audit recording is paused; ${Number(audit.retained_events||0)} accepted events remain in RAM and ${Number(audit.skipped_events||0)} new audit events are gaps. Live delivery avoids this failed audit writer. Preserve a backup and check the database offline; increasing disk/RAM budgets or model Rebuild will not repair it.</div>`:'';
    const allocation=budget.budget_mode==='auto'&&Number.isFinite(Number(budget.auto_use_percent))
      ?` Configured disk allocation: ${Number(budget.auto_use_percent)}%.`:'';
    const cleanupNotice=recovery.active||Number(recovery.deleted)>0
      ?`<div class="${recovery.active?'notice':'history-meta'}" role="status">Automatic diagnostic cleanup: ${!recovery.active?'up to date':recovery.reason==='protected_or_no_disposable_data'?'remaining data are protected':recovery.reason==='waiting_for_checkpoint'?'waiting for disk checkpoint':escLocal(recovery.reason||'working')}. Removed ${Number(recovery.deleted||0)} rows. Database used: ${(Number(budget.database_used_bytes||0)/1073741824).toFixed(2)} GiB / ${(Number(budget.database_max_bytes||0)/1073741824).toFixed(2)} GiB.${allocation} Models, preferences and replay history stay protected.</div>`:'';
    const storageNotice=evidence.paused
      ?`<div class="notice" role="status">Candidate Shadow observations paused: ${escLocal(evidence.storage_reason||evidence.reason||'evidence buffer full')}. Retained observations: ${Number(evidence.pending||0)}/${Number(evidence.max_items||0)}. New observations remain gaps until storage recovers. Automatic background cleanup will reclaim eligible diagnostics.</div>`:'';
    const activity=active.length
      ?active.map(item=>`<div class="runtime-debug-active"><b>${escLocal(item.operation||'work')}</b><span>${escLocal(item.thread||'')} · ${ms(item.age_ms)}${fieldSummary(item.fields)?' · '+fieldSummary(item.fields):''}</span></div>`).join('')
      :`<div class="empty">${heavy?`Heavy job: ${escLocal(heavy)}`:'No traced operation is active right now.'}</div>`;
    node.innerHTML=`
      <div class="section-title runtime-debug-title">
        <div>
          <h2>Runtime debug log</h2>
          <span>Opt-in RAM trace · event → intent latency + current execution</span>
        </div>
        <div class="runtime-debug-controls">
          <button class="${enabled?'danger':'primary'}" id="runtimeDebugToggle">${enabled?'Stop debug log':'Start debug log'}</button>
          <button class="ghost" id="runtimeDebugDownload" ${Number(dbg.entries||0)<=0&&!active.length?'disabled':''}>Download log</button>
        </div>
      </div>
      ${corruptionNotice}
      ${storageNotice}
      ${cleanupNotice}
      ${storageHealth}
      <div class="history-grid runtime-debug-grid">
        <div><b>${ms(metric.recent_p95_ms)}</b><span>event → intent p95 · last 60 s</span></div>
        <div><b>${ms(metric.p95_ms)}</b><span>event → intent p95 · retained telemetry</span></div>
        <div><b>${ms(ingress.recent_p95_ms)}</b><span>WS receive → decision p95 · last 60 s</span></div>
        <div><b>${enabled?'ON':'OFF'}</b><span>debug logging</span></div>
        <div><b>${Number(dbg.entries||0).toLocaleString()}</b><span>trace rows in RAM · max ${Number(dbg.capacity||4096).toLocaleString()}</span></div>
      </div>
      <div class="runtime-debug-current">
        <div class="history-timing"><b>Currently executing</b><span>${heavy?`Heavy job: ${escLocal(heavy)}`:'Heavy job: idle'} · ${active.length} traced span${active.length===1?'':'s'}</span></div>
        ${activity}
      </div>
      <div class="history-meta">
        <span>${Number(metric.recent_count||0)} event→intent samples in the recent window</span>
        <span>${Number(ingress.recent_count||0)} WS→decision samples · includes parse and ingress waiting; existing event→intent starts inside Engine</span>
        <span>${Number(dbg.dropped_entries||0)} overwritten trace rows</span>
        <span>Logging is disabled by default and does not write to disk.</span>
      </div>`;
    const toggle=document.getElementById('runtimeDebugToggle');
    const download=document.getElementById('runtimeDebugDownload');
    if(toggle)toggle.onclick=()=>window.toggleRuntimeDebugLog?.(toggle,!enabled);
    if(download)download.onclick=()=>window.downloadRuntimeDebugLog?.(download);
  }

  window.toggleRuntimeDebugLog=async(button,enabled)=>{
    if(button?.dataset?.busy==='1')return;
    const original=button?.textContent||'';
    if(button){button.dataset.busy='1';button.disabled=true;button.textContent=enabled?'Starting…':'Stopping…';}
    try{
      const result=await request('api/debug/runtime-log',{
        method:'POST',
        body:JSON.stringify({enabled:Boolean(enabled),clear:Boolean(enabled)}),
      });
      const status={...(typeof lastStatus==='object'?lastStatus:{}),runtime_debug:result,heavy_job:result.heavy_job};
      render(status);
      try{await window.load?.();}catch(_e){}
    }catch(error){
      alert('Runtime debug log: '+(error?.message||String(error)));
      if(button&&button.isConnected){button.disabled=false;button.textContent=original;}
    }finally{
      if(button&&button.isConnected)delete button.dataset.busy;
    }
  };

  window.downloadRuntimeDebugLog=button=>{
    if(button?.dataset?.busy==='1')return;
    if(button){button.dataset.busy='1';button.disabled=true;button.textContent='Preparing…';}
    const anchor=document.createElement('a');
    anchor.href='api/debug/runtime-log/download';
    anchor.download='adaptive-ai-runtime-debug.json';
    anchor.style.display='none';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    if(button){
      button.textContent='Downloaded ✓';
      setTimeout(()=>{
        if(button.isConnected){button.disabled=false;button.textContent='Download log';delete button.dataset.busy;}
      },1500);
    }
  };

  window.renderRuntimeDebugDiagnostics=render;
  window.__runtimeDebugUiInstalled=true;
  try{if(typeof lastStatus==='object')render(lastStatus);}catch(_e){}
})();
