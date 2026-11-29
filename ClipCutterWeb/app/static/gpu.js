(() => {
  const $ = id => document.getElementById(id), form = $("gpu-form"), fields = $("gpu-fields");
  const stringKeys = ["salad_organization","salad_project","salad_container_group","worker_gateway"];
  const numberKeys = ["image_pull_threshold","image_pull_seconds","salad_max_reallocations","salad_reallocate_cooldown","parallel"];
  let csrf = null, saving = false, refreshing = false, acting = false, configured = false;
  let instanceSignature = null, manualRefreshPending = false;
  let workerGroupStatus = null, startConfigDisabled = true;
  function updateStart(){setDisabled("gpu-start",acting||startConfigDisabled||workerGroupStatus!=="stopped");}
  function setText(id,value){const el=$(id);if(el.textContent!==value)el.textContent=value;}
  function setDisabled(id,value){const el=$(id);if(el.disabled!==value)el.disabled=value;}
  function clearInstances(){if($("gpu-instances").children.length)$("gpu-instances").replaceChildren();instanceSignature=null;}
  async function api(path, method="GET", data) {
    const headers = {Accept:"application/json"};
    if (method !== "GET") {
      if (!csrf) {
        const response = await fetch("/api/v1/auth/csrf",{cache:"no-store",credentials:"same-origin"});
        if (!response.ok) throw Error("Session unavailable");
        csrf = (await response.json()).csrf_token;
      }
      headers["X-CSRF-Token"] = csrf; headers["Content-Type"]="application/json";
    }
    const response=await fetch("/api/v1/gpu"+path,{method,headers,cache:"no-store",credentials:"same-origin",body:data===undefined?undefined:JSON.stringify(data)});
    if (!response.ok) {
      if ([401,403].includes(response.status)) csrf=null;
      const body=await response.json().catch(()=>({}));
      throw Error(typeof body.detail==="string"?body.detail:"GPU request failed ("+response.status+")");
    }
    return response.json();
  }
  function rule() {
    const f=form.elements;
    $("gpu-rule").textContent="Keep the instance if image download reaches "+f.image_pull_threshold.value+"% within "+f.image_pull_seconds.value+" seconds. Otherwise reallocate up to "+f.salad_max_reallocations.value+" times per cycle, with "+f.salad_reallocate_cooldown.value+" seconds between attempts; after an exhausted cycle wait 5 minutes and retry automatically.";
  }
  function apply(cfg) {
    for (const k of [...stringKeys,...numberKeys,"auto_start"]) form.elements[k].value=String(cfg[k]);
    for (const k of ["salad_key","worker_key"]) form.elements[k].value="";
    for (const k of ["clear_salad_key","clear_worker_key"]) form.elements[k].checked=false;
    $("gpu-salad-key-state").textContent=cfg.salad_key_configured?"Key configured":"Key not configured";
    $("gpu-worker-key-state").textContent=cfg.worker_key_configured?"Token configured":"Token not configured";
    $("gpu-capability").textContent=cfg.message;
    configured=Boolean(cfg.group_configured&&cfg.salad_key_configured);
    fields.disabled=false; $("gpu-refresh").disabled=!configured;
    controls(cfg);
    rule();
  }
  function controls(cfg){
    const enabled=cfg.dispatch_enabled===true,s=cfg.scheduler||{};
    for(const action of ["start","stop","retry","pause","resume"]){
      const queueAction=action==="pause"||action==="resume";
      const disabled=acting||(!queueAction&&!enabled)||(["start","stop"].includes(action)&&cfg.auto_start)||(action==="pause"&&s.paused)||(action==="resume"&&(!s.paused||s.action==="stop"));
      if(action==="start"){startConfigDisabled=disabled||s.action==="start";updateStart();}
      else setDisabled("gpu-"+action,disabled);
    }
    setText("gpu-capability",(enabled?"Scheduler enabled":"Scheduler gated")+" · Queue: "+(s.paused?"Paused":"Active")+" · "+(s.status||"offline"));
    $("gpu-capability").title=cfg.message;
  }
  for(const action of ["start","stop","retry","pause","resume"]){
    $("gpu-"+action).onclick=async()=>{
      if(acting||(action==="start"&&$("gpu-start").disabled))return;acting=true;
      for(const name of ["start","stop","retry","pause","resume"])$("gpu-"+name).disabled=true;
      try{await api("/actions/"+action,"POST");if(action==="start")startConfigDisabled=true;$("gpu-action-status").textContent="Action accepted.";}
      catch(e){$("gpu-action-status").textContent=e.message;}
      finally{acting=false;try{controls(await api("/config"));}catch(e){startConfigDisabled=true;updateStart();$("gpu-action-status").textContent=e.message;}}
    };
  }
  form.addEventListener("input",rule);
  form.addEventListener("submit",async event=>{
    event.preventDefault(); if(saving)return;
    const data={}, f=form.elements;
    for(const k of stringKeys)data[k]=f[k].value.trim();
    for(const k of numberKeys)data[k]=Number(f[k].value);
    for(const k of ["salad_key","worker_key"])data[k]=f[k].value;
    for(const k of ["clear_salad_key","clear_worker_key"])data[k]=f[k].checked;
    data.auto_start=f.auto_start.value==="true";
    saving=true;fields.disabled=true;
    $("gpu-save-status").textContent="Saving…";
    try{const cfg=await api("/config","POST",data);workerGroupStatus=null;apply(cfg);$("gpu-save-status").textContent=cfg.dispatch_enabled?"Saved.":"Saved. GPU scheduler not active.";setText("gpu-status","Status not checked for saved configuration.");clearInstances();}
    catch(error){$("gpu-save-status").textContent=error.message;}
    finally{fields.disabled=false;saving=false;}
  });
  async function refreshStatus(live=false){
    if(saving||!configured||document.hidden)return;
    if(refreshing){if(live)manualRefreshPending=true;return;}
    refreshing=true;
    if(live){setDisabled("gpu-refresh",true);setText("gpu-status","Checking SaladCloud…");}
    try{
      const result=await api(live?"/status":"/status/cached");
      if(saving)return;
      const message=(result.observed_at?"Last checked: "+new Date(result.observed_at*1000).toLocaleString()+" | ":"")+"Group: "+result.status+" | replicas: "+(result.replicas??"unknown")+" | autostart: "+(result.autostart_policy??"unknown")+" | "+(result.dedicated_group_compatible?"Dedicated group settings valid":"Blocked: "+(result.group_blocker||"group settings not verified"));
      setText("gpu-status",message);
      workerGroupStatus=result.status;updateStart();
      const rows=result.instances||[],signature=JSON.stringify(rows);
      if(signature!==instanceSignature){
        const fragment=document.createDocumentFragment();
        for(const item of rows){const tr=document.createElement("tr");
          for(const val of [item.id,item.state,item.pulling_progress===null?null:item.pulling_progress+"%",item.ready,item.update_time]){const td=document.createElement("td");td.textContent=String(val??"Unknown");tr.append(td);}
          fragment.append(tr);
        }
        if(rows.length||$("gpu-instances").children.length)$("gpu-instances").replaceChildren(fragment);
        instanceSignature=signature;
      }
    }catch(error){if(!saving){setText("gpu-status","Status unavailable: "+error.message);workerGroupStatus=null;updateStart();clearInstances();}}
    finally{
      refreshing=false;
      if(live)setDisabled("gpu-refresh",!configured);
      if(manualRefreshPending){manualRefreshPending=false;void refreshStatus(true);}
    }
  }
  $("gpu-refresh").addEventListener("click",()=>refreshStatus(true));
  api("/config").then(cfg=>{apply(cfg);return refreshStatus();}).catch(error=>{$("gpu-capability").textContent=error.message;});
  const defaultsForm=$("extractor-defaults-form"),defaultsFields=$("extractor-defaults-fields");
  function applyDefaults(cfg){
    for(const k of ["output_folder","reference_mode","mode","threshold","scan_quality"])defaultsForm.elements[k].value=cfg[k]??"";
    defaultsFields.disabled=false;
  }
  async function saveDefaults(data){
    defaultsFields.disabled=true;setText("extractor-defaults-status","Saving…");
    try{applyDefaults(await api("/extractor-defaults","POST",data));setText("extractor-defaults-status","Saved. Applies to new requests.");}
    catch(e){setText("extractor-defaults-status",e.message);}
    finally{defaultsFields.disabled=false;}
  }
  defaultsForm.addEventListener("submit",e=>{
    e.preventDefault();const f=defaultsForm.elements;
    void saveDefaults({output_folder:f.output_folder.value.trim()||null,reference_mode:f.reference_mode.value,mode:f.mode.value,threshold:Number(f.threshold.value),scan_quality:f.scan_quality.value});
  });
  $("extractor-defaults-reset").onclick=()=>void saveDefaults({});
  api("/extractor-defaults").then(applyDefaults).catch(e=>setText("extractor-defaults-status",e.message));
  const proxyForm=$("proxy-profile-form"), proxySelection=$("proxy-selection-form"), proxyFields=$("proxy-fields");
  let proxyState=null, proxyBusy=false;
  function profileOptions(el,placeholder,selected){
    el.replaceChildren(new Option(placeholder,""));
    for(const p of proxyState.profiles)el.add(new Option(p.name+" · "+p.host+":"+p.port,p.id));
    el.value=selected||"";
  }
  function editProxy(){
    const p=proxyState.profiles.find(x=>x.id===$("proxy-edit").value);
    for(const k of ["name","host","port","username"])proxyForm.elements[k].value=p?String(p[k]):"";
    proxyForm.elements.password.value="";
    proxyForm.elements.password.placeholder=p&&p.has_password?"Blank retains saved password":"Optional password";
    $("proxy-delete").disabled=!p;
  }
  function applyProxy(state,editId=""){
    proxyState=state;
    profileOptions($("proxy-edit"),"Add new profile",editId);
    profileOptions(proxySelection.elements.primary_id,"Select profile",state.primary_id);
    profileOptions(proxySelection.elements.fallback_id,"None",state.fallback_id);
    proxySelection.elements.enabled.value=String(state.enabled);
    editProxy();
    proxyFields.disabled=false;
  }
  async function proxyAction(fn){
    if(proxyBusy)return;
    proxyBusy=true;proxyFields.disabled=true;setText("proxy-status","Saving…");
    try{const state=await fn();applyProxy(state);setText("proxy-status","Saved. Applies to next YouTube download.");}
    catch(error){setText("proxy-status",error.message);}
    finally{proxyForm.elements.password.value="";proxyFields.disabled=false;proxyBusy=false;}
  }
  $("proxy-edit").addEventListener("change",editProxy);
  proxyForm.addEventListener("submit",event=>{
    event.preventDefault();
    const f=proxyForm.elements;
    const data={id:$("proxy-edit").value,name:f.name.value.trim(),host:f.host.value.trim(),port:Number(f.port.value),username:f.username.value,password:f.password.value};
    void proxyAction(()=>api("/youtube-proxy/profiles","POST",data));
  });
  proxySelection.addEventListener("submit",event=>{
    event.preventDefault();
    const f=proxySelection.elements;
    const data={enabled:f.enabled.value==="true",primary_id:f.primary_id.value,fallback_id:f.fallback_id.value};
    void proxyAction(()=>api("/youtube-proxy/selection","POST",data));
  });
  $("proxy-delete").addEventListener("click",()=>{
    const id=$("proxy-edit").value;
    if(id&&window.confirm("Delete this proxy profile?"))void proxyAction(()=>api("/youtube-proxy/profiles/"+encodeURIComponent(id),"DELETE"));
  });
  api("/youtube-proxy").then(state=>applyProxy(state)).catch(error=>setText("proxy-status",error.message));
  const timer=setInterval(async()=>{if(!document.hidden&&!saving){try{controls(await api("/config"));}catch(e){startConfigDisabled=true;for(const a of ["start","stop","retry","pause","resume"])$("gpu-"+a).disabled=true;}}},10000);
  const statusTimer=setInterval(()=>refreshStatus(false),10000);
  window.addEventListener("pagehide",()=>{clearInterval(timer);clearInterval(statusTimer);},{once:true});
})();
