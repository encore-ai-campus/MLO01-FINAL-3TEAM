/* V.I.P Mac, Prometheus firing alerts. Same origin and current Grafana session only. */
(() => {
  'use strict';
  if (window.top !== window || document.querySelector('vip-active-alerts')) return;
  const host = document.createElement('vip-active-alerts');
  host.dataset.version='scoped-v2';
  document.body.append(host);
  const root = host.attachShadow({mode:'open'});
  root.innerHTML = `
  <style>
    :host{font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo",sans-serif;letter-spacing:-.015em;color:#142244;line-height:1.45}
    [hidden]{display:none!important} *{box-sizing:border-box}
    #wrap{position:fixed;inset:0;z-index:1800;display:grid;place-items:center;background:#15234127;pointer-events:none;--tone:#ab2036;--chip:#ffe5eb;--dot:#de3856}
    #wrap.warn{--tone:#8d4506;--chip:#fff0d3;--dot:#e58217}
    .card{width:min(500px,calc(100vw - 34px));display:flex;flex-direction:column;max-height:min(520px,84vh);pointer-events:auto;border:1px solid #ffffffea;border-radius:26px;background:linear-gradient(140deg,#fffffffa,#f3f4fff2);backdrop-filter:blur(30px);box-shadow:0 22px 80px #14214d47,0 3px 8px #14214d1c,inset 0 1px 0 #fff;overflow:hidden}
    .top,.bottom,.label,.sub,.pill,.alarm{display:flex;align-items:center}
    .top{gap:13px;padding:22px 22px 17px}
    .alarm{border-radius:15px;background:var(--chip);color:var(--tone);width:46px;height:46px;justify-content:center;flex-shrink:0}
    .cap{font-size:11px;color:#516182;letter-spacing:.085em;font-weight:750}
    h2{font-size:21px;margin:2px 0 0;color:#152448;line-height:1.2;letter-spacing:-.04em}
    button{cursor:pointer;font:inherit;pointer-events:auto;color:#394c74;border:1px solid #cad2e9;background:#ffffffc7;font-weight:650;font-size:13px;white-space:nowrap}
    button:hover{background:#f2f5ff;border-color:#879bd3}button:focus-visible{outline:3px solid #4278e9;outline-offset:2px}
    #small{margin-left:auto;border-radius:13px;padding:7px 11px}
    #items{overflow-y:auto;overscroll-behavior:contain;padding:0 20px;scrollbar-width:thin}
    article{padding:14px 16px;margin-bottom:8px;background:#ffffffc9;border:1px solid #dfe5f2;border-radius:16px}
    .label{gap:8px;flex-wrap:wrap;color:#506183;font-size:12px;overflow-wrap:anywhere}
    .severity{font-weight:750;background:#ffebcf;color:#934608;padding:3px 9px;border-radius:9px}
    .critical{background:#ffe5eb;color:#ab2036}
    strong{display:block;color:#142244;font-size:17px;line-height:1.36;letter-spacing:-.025em;margin:9px 0 5px;overflow-wrap:anywhere;white-space:normal;word-break:keep-all}
    .sub{color:#536588;font-size:13px;gap:6px;flex-wrap:wrap;overflow-wrap:anywhere}
    .bottom{padding:10px 23px 17px;color:#546685;font-size:12px;justify-content:space-between;gap:10px;flex-wrap:wrap}
    .bad{color:#a93b16;font-weight:700}
    .pill{position:fixed;bottom:24px;right:24px;gap:10px;padding:12px 19px;background:#fff;border-radius:24px;box-shadow:0 6px 24px #16235933;color:var(--tone);font-size:15px}
    .pill::before{content:"";width:9px;height:9px;background:var(--dot);border-radius:50%;box-shadow:0 0 0 4px var(--chip)}
    #wrap.shrink{background:transparent}#wrap.shrink .card,#wrap:not(.shrink) .pill{display:none}
    @media(max-width:490px){.top{padding:17px 14px}.top h2{font-size:17px}.cap{font-size:10px}#items{padding:0 12px}.bottom{padding:10px 16px 16px}.alarm{width:36px;height:36px}}
    @media(min-width:800px){
      :host([data-kiosk]) .card{transform:scale(1.5);max-height:min(520px,60vh)}
      :host([data-kiosk]) .pill{transform-origin:bottom right;transform:scale(1.5)}
    }
  </style>
  <div id="wrap" hidden>
    <section class="card" aria-labelledby="title" role="region">
      <div class="top">
        <div class="alarm"><svg width="26" height="26" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M5 10a7 7 0 0 1 14 0v3l2 4H3l2-4ZM10 20a2.4 2.4 0 0 0 4 0M12 7v3m0 3h.01"/></svg></div>
        <div><div class="cap">V.I.P  ·  MONITORING</div><h2 id="title" aria-live="assertive"></h2></div>
        <button id="small" type="button">접기</button>
      </div>
      <div id="items"></div>
      <div class="bottom"><span id="hint">모든 경보가 해제되면 자동으로 닫힙니다</span><span id="stamp"></span></div>
    </section>
    <button type="button" class="pill" id="pill"></button>
  </div>`;
  const byId = id => root.getElementById(id);
  const wrap=byId('wrap'),list=byId('items'),pill=byId('pill'),hint=byId('hint');
  let active=new Set(), prev='',pending=null, due=0, failures=0;
  const clock=(v,date=false)=>new Intl.DateTimeFormat('ko-KR',{timeZone:'Asia/Seoul',hourCycle:'h23',hour:'2-digit',minute:'2-digit',second:'2-digit',...(date?{month:'2-digit',day:'2-digit'}:{})}).format(v);
  let currentBoard='';
  function board(){
    const {pathname,search}=location, params=new URLSearchParams(search);
    host.toggleAttribute('data-kiosk',params.has('kiosk'));
    if(params.has('editPanel'))return '';
    if(pathname==='/' && document.querySelector('[data-testid$="dashboard controls"] a[href^="/d/vip-pg-ha"]'))return 'vip-infra';
    return pathname.match(/^\/d\/(vip-infra|vip-pg-ha|vip-latency)(?:\/|$)/)?.[1] || '';
  }
  function shrink(on){wrap.classList.toggle('shrink',on)}
  byId('small').onclick=()=>{shrink(true);pill.focus({preventScroll:true})};
  pill.onclick=()=>{shrink(false);byId('small').focus({preventScroll:true})};
  root.addEventListener('keydown',e=>{if(e.key==='Escape'&&!wrap.hidden){e.stopPropagation();shrink(true);pill.focus({preventScroll:true})}});
  function append(parent,tag,cls,text){
    const el=document.createElement(tag);el.className=cls;el.textContent=String(text).slice(0,360);parent.append(el);return el;
  }
  const key=a=>JSON.stringify([Object.entries(a.labels).sort(),a.activeAt]);
  function render(alerts){
    const rows=alerts.filter(a=>a.state==='firing'&&a.labels?.alertname && a.labels.dashboard===currentBoard);
    rows.sort((a,b)=>Number(b.labels.severity==='critical')-Number(a.labels.severity==='critical')||String(b.activeAt).localeCompare(String(a.activeAt)));
    const keys=rows.map(key);
    if(keys.some(k=>!active.has(k)))shrink(false);
    active=new Set(keys);
    if(!rows.length){wrap.hidden=true;list.replaceChildren();prev='';return}
    const label='경보 발생 중 '+rows.length+'건';
    wrap.hidden=false; wrap.classList.toggle('warn',!rows.some(a=>a.labels.severity==='critical'));
    pill.textContent=label;
    hint.textContent='모든 경보가 해제되면 자동으로 닫힙니다';hint.className='';
    byId('stamp').textContent=clock(Date.now())+' 확인';
    const fingerprint=JSON.stringify([keys,rows.map(a=>a.annotations?.summary)]);
    if(fingerprint===prev)return;
    prev=fingerprint;byId('title').textContent=label;
    const frag=document.createDocumentFragment();
    for(const a of rows){
      const l=a.labels,critical=l.severity==='critical',article=document.createElement('article');
      const strip=append(article,'div','label','');
      append(strip,'span','severity'+(critical?' critical':''),critical?'심각':l.severity==='warning'?'주의':'알림');
      append(strip,'span','',l.alertname);
      append(article,'strong','',a.annotations?.summary || l.alertname);
      const time=Date.parse(a.activeAt);
      const detail=[l.node,l.component,l.service,l.unit,l.mount,l.cluster,l.proxy,l.route,l.stage].filter(Boolean);
      if(!detail.length)detail.push(l.job==='pg-ha'?'PostgreSQL HA':l.job||'인프라');
      if(Number.isFinite(time))detail.push(clock(time,true)+' 시작 (KST)');
      append(article,'div','sub',detail.join('  ·  '));
      frag.append(article);
    }
    list.replaceChildren(frag);list.scrollTop=0;
  }
  async function tick(){
    const selected=board();
    if(selected!==currentBoard){
      pending?.abort();
      currentBoard=selected;
      render([]);shrink(false);due=0;failures=0;
    }
    if(!selected)return;
    if(pending||Date.now()<due||document.hidden)return;
    due=Date.now()+10000;
    const ctl=pending=new AbortController(),timer=setTimeout(()=>ctl.abort(),7500);
    try{
      const r=await fetch('/api/datasources/proxy/uid/vip-mac/api/v1/alerts',{credentials:'same-origin',cache:'no-store',signal:ctl.signal,headers:{Accept:'application/json'}});
      if(!r.ok)throw new Error('alerts unavailable');
      const data=await r.json();
      if(data.status!=='success'||!Array.isArray(data.data?.alerts))throw new Error('invalid result');
      if(selected!==board()||ctl.signal.aborted)return;
      failures=0;render(data.data.alerts);
    }catch(e){
      if(!ctl.signal.aborted&&selected===board()&&++failures>=2){
        hint.textContent='경보 조회 실패 · 마지막 확인 상태입니다';hint.className='bad';
        wrap.hidden=false;
        pill.textContent=active.size?'경보 '+active.size+'건 · 갱신 실패':'경보 조회 실패';
        if(!active.size)shrink(true);
      }
    }finally{clearTimeout(timer);pending=null}
  }
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){due=0;tick()}});
  window.addEventListener('pageshow',()=>{due=0;tick()});
  setInterval(tick,1000);tick();
})();
