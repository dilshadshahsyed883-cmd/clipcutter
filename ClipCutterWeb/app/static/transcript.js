(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const root = $("transcript-studio");
  if (!root) return;
  let csrf = null, refreshing = false, saving = false, paused = false, selectedJob = null, jobs = [];
  const labels = {pending:"Pending",downloading:"Downloading audio",uploading:"Uploading to Groq",transcribing:"Transcribing",completed:"Completed",failed:"Failed",cancelled:"Cancelled"};
  async function api(path,method="GET",body){
    const headers={Accept:"application/json"};
    if(method!=="GET"){
      if(!csrf){const token=await fetch("/api/v1/auth/csrf",{credentials:"same-origin",cache:"no-store"});if(!token.ok)throw Error("Session unavailable");csrf=(await token.json()).csrf_token;}
      headers["X-CSRF-Token"]=csrf;headers["Content-Type"]="application/json";
    }
    const response=await fetch("/api/v1/transcripts"+path,{method,headers,credentials:"same-origin",cache:"no-store",body:body===undefined?undefined:JSON.stringify(body)});
    if(!response.ok){if([401,403].includes(response.status))csrf=null;const data=await response.json().catch(()=>({}));throw Error(typeof data.detail==="string"?data.detail:"Transcript request failed ("+response.status+")");}
    return response.json();
  }
  function setView(view){
    root.querySelectorAll("[data-view]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.view===view)));
    root.querySelectorAll("[data-panel]").forEach(p=>p.hidden=p.dataset.panel!==view);
  }
  root.querySelectorAll("[data-view]").forEach(b=>b.addEventListener("click",()=>setView(b.dataset.view)));
  function button(label,action,className="studio-secondary"){
    const b=document.createElement("button");b.type="button";b.className=className;b.textContent=label;b.addEventListener("click",action);return b;
  }
  function jobTitle(job){
    try{const url=new URL(job.source),id=url.searchParams.get("v")||url.pathname.replace(/^\/+/,"");return /^[A-Za-z0-9_-]{11}$/.test(id)?id:"Transcript "+job.id.slice(0,8);}
    catch{return "Transcript "+job.id.slice(0,8);}
  }
  async function download(job,format){
    const response=await fetch("/api/v1/transcripts/"+encodeURIComponent(job.id)+"/download?format="+format,{credentials:"same-origin",cache:"no-store"});
    if(!response.ok){const data=await response.json().catch(()=>({}));throw Error(typeof data.detail==="string"?data.detail:"Download unavailable");}
    const url=URL.createObjectURL(await response.blob()),a=document.createElement("a");a.href=url;a.download="transcript-"+job.id.slice(0,8)+"."+format;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);
  }
  async function showTranscript(job){
    try{
      const detail=await api("/"+encodeURIComponent(job.id));selectedJob=detail;
      $("transcript-output-title").textContent=jobTitle(job);
      $("transcript-output-state").textContent=labels[detail.state]||detail.state;
      $("transcript-output-note").textContent=detail.segments.length?detail.segments.length+" timestamped segments · Model: "+(detail.model||"Groq"):"Transcript text · Segment timestamps were not returned by Groq";
      $("transcript-text").value=detail.transcript||"";
      $("transcript-download-txt").disabled=detail.state!=="completed";
      $("transcript-download-srt").disabled=detail.state!=="completed"||!detail.segments.length;
      setView("outputs");
    }catch(error){$("transcript-status").textContent=error.message;}
  }
  function renderJobs(){
    const list=$("transcript-jobs");list.replaceChildren();
    if(!jobs.length){const empty=document.createElement("p");empty.className="studio-queue-empty studio-note";empty.textContent="No transcript requests yet.";list.append(empty);return;}
    for(const job of jobs){
      const card=document.createElement("article");card.className="studio-queue-job transcript-job";
      const info=document.createElement("div");info.className="studio-queue-job-info";
      const title=document.createElement("strong");title.textContent=jobTitle(job);
      const state=document.createElement("span");state.className="transcript-state";state.textContent=labels[job.state]||job.state;
      const message=document.createElement("p");message.className="studio-note";message.textContent=job.message||"";
      info.append(title,state,message);
      if(job.progress!==null&&job.progress!==undefined){const progress=document.createElement("progress");progress.max=100;progress.value=Math.max(0,Math.min(100,Number(job.progress)||0));progress.setAttribute("aria-label","Transcript progress");info.append(progress);}
      const actions=document.createElement("div");actions.className="studio-actions studio-queue-job-actions";
      if(job.state==="completed"){
        actions.append(button("View Transcript",()=>void showTranscript(job)));
        actions.append(button("TXT",()=>void download(job,"txt").catch(e=>$("transcript-status").textContent=e.message)));
        const srt=button("SRT",()=>void download(job,"srt").catch(e=>$("transcript-status").textContent=e.message));
        srt.disabled=!job.has_timestamps;
        actions.append(srt);
      }else if(job.state==="failed")actions.append(button("Retry",()=>void jobAction(job,"retry")));
      else if(job.state==="pending")actions.append(button("Cancel",()=>void jobAction(job,"cancel"),"studio-danger"));
      card.append(info,actions);list.append(card);
    }
  }
  async function jobAction(job,action){
    try{await api("/"+encodeURIComponent(job.id)+"/"+action,"POST",{});$("transcript-status").textContent=action==="retry"?"Transcript queued for retry.":"Pending transcript cancelled.";await refresh();}
    catch(error){$("transcript-status").textContent=error.message;}
  }
  function renderMetrics(){
    const count=state=>jobs.filter(job=>job.state===state).length,metrics=$("transcript-queue-metrics");metrics.replaceChildren();
    for(const [name,value] of [["Pending",count("pending")],["Downloading",count("downloading")],["Uploading",count("uploading")],["Transcribing",count("transcribing")],["Completed",count("completed")],["Failed",count("failed")]]){
      const item=document.createElement("span");item.append(document.createTextNode(name+" "));const strong=document.createElement("strong");strong.textContent=String(value);item.append(strong);metrics.append(item);
    }
    $("transcript-queue-status").textContent=paused?"Paused":(count("downloading")+count("uploading")+count("transcribing")?"Running":(count("pending")?"Queued":"Idle"));
    $("transcript-pause").disabled=paused;$("transcript-resume").disabled=!paused;
  }
  async function refresh(){
    if(refreshing||document.hidden)return;refreshing=true;
    try{const data=await api("");jobs=data.jobs||[];paused=Boolean(data.paused);renderMetrics();renderJobs();}
    catch(error){$("transcript-status").textContent="Queue refresh failed: "+error.message;}
    finally{refreshing=false;}
  }
  $("transcript-form").addEventListener("submit",async event=>{
    event.preventDefault();if(saving)return;const source=$("transcript-form").elements.source.value.trim();if(!source)return;
    saving=true;const trigger=$("transcript-submit"),old=trigger.textContent;trigger.disabled=true;trigger.textContent="Queueing…";$("transcript-status").textContent="Submitting transcript request…";
    try{
      const result=await api("","POST",{source,request_id:crypto.randomUUID().replaceAll("-","")});
      $("transcript-form").elements.source.value="";$("transcript-status").textContent="Queued "+jobTitle(result)+".";setView("queue");await refresh();
    }catch(error){$("transcript-status").textContent=error.message;}
    finally{saving=false;trigger.disabled=false;trigger.textContent=old;}
  });
  $("transcript-pause").addEventListener("click",async()=>{try{await api("/queue/pause","POST",{});await refresh();}catch(error){$("transcript-status").textContent=error.message;}});
  $("transcript-resume").addEventListener("click",async()=>{try{await api("/queue/resume","POST",{});await refresh();}catch(error){$("transcript-status").textContent=error.message;}});
  $("transcript-download-txt").addEventListener("click",()=>{if(selectedJob)void download(selectedJob,"txt").catch(e=>$("transcript-status").textContent=e.message);});
  $("transcript-download-srt").addEventListener("click",()=>{if(selectedJob)void download(selectedJob,"srt").catch(e=>$("transcript-status").textContent=e.message);});
  refresh();const timer=setInterval(refresh,5000);window.addEventListener("pagehide",()=>clearInterval(timer),{once:true});
})();
