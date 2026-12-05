(() => {
  const $ = id => document.getElementById(id), form = $("gpu-form"), fields = $("gpu-fields"), automationFields = $("gpu-automation-fields");
  let savedConfig=null;
  function disableConfig(value){fields.disabled=value;automationFields.disabled=value;}
  for(const trigger of document.querySelectorAll("[data-open-dialog]")){
    trigger.onclick=()=>{
      const dialog=$(trigger.dataset.openDialog);
      if(saving)return;
      if(savedConfig&&(dialog.id==="gpu-connection"||dialog.id==="gpu-automation"))loadConfigFields(savedConfig);
      if(dialog.id==="gpu-groq")void loadGroqConfig();
      dialog.showModal();
    };
  }
  for(const dialog of document.querySelectorAll(".studio-settings-dialog")){
    dialog.querySelector("[data-close-dialog]").onclick=()=>dialog.close();
    dialog.addEventListener("cancel",e=>{if(saving)e.preventDefault();});
    dialog.addEventListener("close",()=>{
      if(dialog.id==="gpu-connection"){
        for(const k of ["salad_key","worker_key"])form.elements[k].value="";
      }
      if(dialog.id==="gpu-proxy")$("proxy-profile-form").elements.password.value="";
      if(dialog.id==="gpu-groq"){
        $("groq-api-key").value="";
        $("groq-clear-key").checked=false;
      }
    });
  }
  const stringKeys = ["salad_organization","salad_project","salad_container_group","worker_gateway"];
  const numberKeys = ["image_pull_threshold","image_pull_seconds","salad_max_reallocations","salad_reallocate_cooldown","parallel"];
  let csrf = null, saving = false, refreshing = false, acting = false, configured = false;
  let instanceSignature = null, manualRefreshPending = false;
  let workerGroupStatus = null, workerObservedAt=null, powerConfig=null;
  function workerButtons(status,pending,enabled,busy,fresh){
    if(!enabled||busy||!fresh||pending==="stop"||status==="stopping")return {start:false,stop:false};
    if(!["stopped","running","deploying","starting"].includes(status))return {start:false,stop:false};
    if(pending==="start")return {start:false,stop:false};
    return {start:status==="stopped",stop:status==="running"};
  }
  function updatePower(){
    const s=powerConfig?.scheduler||{},age=Date.now()/1000-workerObservedAt;
    const fresh=workerObservedAt!==null&&age>=-10&&age<90;
    const pending=s.status==="stop_pending_confirmation"?"stop":s.status==="start_pending_confirmation"?"start":null;
    const state=workerButtons(workerGroupStatus,pending,powerConfig?.dispatch_enabled===true&&!powerConfig.auto_start,acting||saving,fresh);
    setDisabled("gpu-start",!state.start);setDisabled("gpu-stop",!state.stop);
  }
  function spin(el,label){const old=el.textContent;el.setAttribute("aria-busy","true");el.textContent=label;el.disabled=true;return ()=>{el.removeAttribute("aria-busy");el.textContent=old;};}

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
  function loadConfigFields(cfg) {
    for (const k of [...stringKeys,...numberKeys,"auto_start"]) form.elements[k].value=String(cfg[k]);
    for (const k of ["salad_key","worker_key"]) form.elements[k].value="";
    for (const k of ["clear_salad_key","clear_worker_key"]) form.elements[k].checked=false;
    rule();
  }
  function apply(cfg) {
    savedConfig=cfg;
    loadConfigFields(cfg);
    $("gpu-salad-key-state").textContent=cfg.salad_key_configured?"Key configured":"Key not configured";
    $("gpu-worker-key-state").textContent=cfg.worker_key_configured?"Token configured":"Token not configured";
    $("gpu-capability").textContent=cfg.message;
    configured=Boolean(cfg.group_configured&&cfg.salad_key_configured);
    disableConfig(false); $("gpu-refresh").disabled=!configured;
    controls(cfg);
    rule();
  }
  function controls(cfg){
    const enabled=cfg.dispatch_enabled===true,s=cfg.scheduler||{};
    powerConfig=cfg;updatePower();
    setText("gpu-capability",(enabled?"Scheduler enabled":"Scheduler gated")+" · Queue: "+(s.paused?"Paused":"Active")+" · "+(s.display_status||"Checking Worker"));
    $("gpu-capability").title=cfg.message;
  }
  for(const action of ["start","stop"]){
    $("gpu-"+action).onclick=async()=>{
      const trigger=$("gpu-"+action);
      if(acting||trigger.disabled)return;acting=true;
      const done=spin(trigger,action==="start"?"Starting…":"Stopping…");updatePower();
      try{
        const state=await api("/actions/"+action,"POST");
        powerConfig={...powerConfig,scheduler:state};
        $("gpu-action-status").textContent=state.display_status||((state.status||"Worker request sent").replaceAll("_"," "));
      }catch(e){$("gpu-action-status").textContent=e.message;}
      finally{
        try{controls(await api("/config"));await refreshStatus(true);}
        catch(e){powerConfig=null;workerGroupStatus=null;$("gpu-action-status").textContent=e.message;}
        finally{acting=false;done();updatePower();}
      }
    };
  }
  form.addEventListener("input",rule);
  form.addEventListener("submit",async event=>{
    event.preventDefault(); if(saving||!savedConfig)return;
    const connection=$("gpu-connection").open, automation=$("gpu-automation").open;
    if(!connection&&!automation)return;
    const panel=connection?$("gpu-connection"):$("gpu-automation");
    for(const el of panel.querySelectorAll("input,select"))if(!el.reportValidity())return;
    const data={}, f=form.elements, note=connection?"gpu-connection-status":"gpu-save-status";
    for(const k of stringKeys)data[k]=connection?f[k].value.trim():savedConfig[k];
    for(const k of numberKeys)data[k]=automation?Number(f[k].value):savedConfig[k];
    for(const k of ["salad_key","worker_key"])data[k]=connection?f[k].value:"";
    for(const k of ["clear_salad_key","clear_worker_key"])data[k]=connection&&f[k].checked;
    data.auto_start=automation?f.auto_start.value==="true":savedConfig.auto_start;
    saving=true;disableConfig(true);const done=spin($(connection?"gpu-save-connection":"gpu-save"),"Saving…");updatePower();
    setText(note,"Saving…");
    try{const cfg=await api("/config","POST",data);workerGroupStatus=null;workerObservedAt=null;apply(cfg);setText(note,cfg.dispatch_enabled?"Saved.":"Saved. GPU scheduler not active.");setText("gpu-status","Status not checked for saved configuration.");clearInstances();}
    catch(error){setText(note,error.message);}
    finally{disableConfig(false);saving=false;done();updatePower();}
  });
  async function refreshStatus(live=false){
    if(saving||!configured||document.hidden)return;
    if(refreshing){if(live)manualRefreshPending=true;return;}
    refreshing=true;
    const done=live?spin($("gpu-refresh"),"Refreshing…"):null;
    if(live){setDisabled("gpu-refresh",true);setText("gpu-status","Checking SaladCloud…");}
    try{
      const result=await api(live?"/status":"/status/cached");
      if(saving)return;
      const message=(result.observed_at?"Last checked: "+new Date(result.observed_at*1000).toLocaleString()+" | ":"")+"Group: "+result.status+" | replicas: "+(result.replicas??"unknown")+" | autostart: "+(result.autostart_policy??"unknown")+" | "+(result.dedicated_group_compatible?"Dedicated group settings valid":"Blocked: "+(result.group_blocker||"group settings not verified"));
      setText("gpu-status",message);
      workerGroupStatus=result.status;workerObservedAt=result.observed_at??null;updatePower();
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
    }catch(error){if(!saving){setText("gpu-status","Status unavailable: "+error.message);workerGroupStatus=null;workerObservedAt=null;updatePower();clearInstances();}}
    finally{
      refreshing=false;
      if(live){done();setDisabled("gpu-refresh",!configured);}
      if(manualRefreshPending){manualRefreshPending=false;void refreshStatus(true);}
    }
  }
  $("gpu-refresh").addEventListener("click",()=>refreshStatus(true));
  api("/config").then(cfg=>{apply(cfg);return refreshStatus();}).catch(error=>{$("gpu-capability").textContent=error.message;});
  const defaultsForm=$("extractor-defaults-form"),defaultsFields=$("extractor-defaults-fields");
  function applyDefaults(cfg){
    for(const k of ["output_folder","mode","threshold","scan_quality"])defaultsForm.elements[k].value=cfg[k]??"";
    defaultsForm.elements.reference_mode.value="library";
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
  const proxyForm=$("proxy-profile-form"),proxyFields=$("proxy-fields");
  let proxyState=null,proxyBusy=false,proxyEditId="";
  function editProxy(p){
    proxyEditId=p?p.id:"";
    setText("proxy-form-title",p?"Edit Proxy Profile":"Add Proxy Profile");
    for(const k of ["name","host","port","username"])proxyForm.elements[k].value=p?String(p[k]):"";
    proxyForm.elements.password.value="";
    proxyForm.elements.password.placeholder=p&&p.has_password?"Blank retains saved password":"Optional password";
    $("proxy-cancel").hidden=!p;
  }
  function applyProxy(state){
    proxyState=state;
    const rows=$("proxy-profiles");rows.replaceChildren();
    setText("proxy-active-status",state.active_id?"Proxy required · Active":"Proxy required · No profile");
    for(const p of state.profiles){
      const active=p.id===state.active_id,tr=document.createElement("tr");
      const info=document.createElement("td"),name=document.createElement("strong"),detail=document.createElement("div");
      name.textContent=p.name;detail.className="studio-note";detail.textContent=p.host+":"+p.port+(p.has_password?" · Password saved":"");
      info.append(name,detail);tr.append(info);
      for(const value of [active?"Active · In use":"Standby",p.username||"—"]){const td=document.createElement("td");td.textContent=value;tr.append(td);}
      const actions=document.createElement("td"),group=document.createElement("div");group.className="studio-actions";
      function button(label,fn,cls="studio-secondary"){const b=document.createElement("button");b.type="button";b.className=cls;b.textContent=label;b.onclick=fn;group.append(b);}
      const path="/youtube-proxy/profiles/"+encodeURIComponent(p.id);
      if(!active)button("Activate",()=>proxyAction(()=>api(path+"/activate","POST")));
      button("Test",()=>proxyAction(()=>api(path+"/test","POST"),true));
      button("Edit",()=>editProxy(p));
      button("Delete",()=>{if(window.confirm("Delete this proxy profile?"))void proxyAction(()=>api(path,"DELETE"));},"studio-danger");
      actions.append(group);tr.append(actions);rows.append(tr);
    }
    if(!state.profiles.length){const tr=document.createElement("tr"),td=document.createElement("td");td.colSpan=4;td.textContent="No proxy saved. YouTube downloads are blocked until a profile is added.";tr.append(td);rows.append(tr);}
    editProxy(null);
  }
  async function proxyAction(fn,test=false){
    if(proxyBusy)return;
    proxyBusy=true;proxyFields.disabled=true;setText("proxy-status",test?"Testing proxy…":"Saving…");
    try{const state=await fn();if(test){setText("proxy-status","Proxy connected · Exit IP: "+state.exit_ip);}else{applyProxy(state);setText("proxy-status","Saved. Applies to next YouTube download.");}}
    catch(error){setText("proxy-status",error.message);}
    finally{proxyForm.elements.password.value="";proxyFields.disabled=false;proxyBusy=false;}
  }
  $("proxy-cancel").onclick=()=>editProxy(null);
  proxyForm.addEventListener("submit",event=>{
    event.preventDefault();
    const f=proxyForm.elements;
    const data={id:proxyEditId,name:f.name.value.trim(),host:f.host.value.trim(),port:Number(f.port.value),username:f.username.value,password:f.password.value};
    void proxyAction(()=>api("/youtube-proxy/profiles","POST",data));
  });
  api("/youtube-proxy").then(state=>{applyProxy(state);proxyFields.disabled=false;}).catch(error=>setText("proxy-status",error.message));
  const reportForm=$("report-hours").form;
  reportForm.addEventListener("submit",async event=>{
    event.preventDefault();const trigger=reportForm.querySelector("button[type=submit]");if(trigger.disabled)return;
    const done=spin(trigger,"Downloading…");
    try{
      const response=await fetch(reportForm.action+"?"+new URLSearchParams(new FormData(reportForm)),{credentials:"same-origin"});
      if(!response.ok)throw Error("Report download failed");
      const url=URL.createObjectURL(await response.blob()),a=document.createElement("a");
      a.href=url;a.download="gpu-performance-report.txt";document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);
    }catch(e){setText("gpu-action-status",e.message);}finally{done();trigger.disabled=false;}
  });
  const timer=setInterval(async()=>{if(!document.hidden&&!saving&&!acting){try{const cfg=await api("/config");if(!acting&&!saving)controls(cfg);}catch(e){powerConfig=null;updatePower();}}},10000);
  const statusTimer=setInterval(()=>refreshStatus(false),10000);
  window.addEventListener("pagehide",()=>{clearInterval(timer);clearInterval(statusTimer);},{once:true});

  let groqBusy=false;
  async function loadGroqConfig(){
    setText("groq-status","Loading Groq configuration…");
    try{
      const cfg=await api("/groq/config");
      $("groq-model").value=cfg.model;
      $("groq-key-state").textContent=cfg.api_key_configured?"API key saved":"API key not configured";
      $("groq-clear-key").checked=false;
      setText("groq-status",cfg.api_key_configured?"Groq is ready for transcript jobs.":"Add an API key to enable transcription.");
    }catch(error){setText("groq-status",error.message);}
  }
  $("groq-test").onclick=async()=>{
    if(groqBusy)return;
    groqBusy=true;const trigger=$("groq-test"),done=spin(trigger,"Testing…");
    setText("groq-status","Checking Groq API credentials…");
    try{
      const result=await api("/groq/test","POST",{
        api_key:$("groq-api-key").value.trim(),model:$("groq-model").value
      });
      setText("groq-status",result.message+" · "+result.model);
    }catch(error){setText("groq-status",error.message);}
    finally{groqBusy=false;done();}
  };
  $("groq-form").addEventListener("submit",async event=>{
    event.preventDefault();
    if(groqBusy)return;
    groqBusy=true;const trigger=$("groq-save"),done=spin(trigger,"Saving…");
    $("groq-test").disabled=true;
    setText("groq-status","Saving Groq configuration…");
    try{
      const cfg=await api("/groq/config","POST",{
        api_key:$("groq-api-key").value.trim(),model:$("groq-model").value,
        clear_api_key:$("groq-clear-key").checked
      });
      $("groq-api-key").value="";
      $("groq-clear-key").checked=false;
      $("groq-key-state").textContent=cfg.api_key_configured?"API key saved":"API key not configured";
      setText("groq-status","Saved. "+(cfg.api_key_configured?"Groq is ready for transcript jobs.":"Add an API key to enable transcription."));
    }catch(error){setText("groq-status",error.message);}
    finally{groqBusy=false;done();$("groq-test").disabled=false;}
  });

})();