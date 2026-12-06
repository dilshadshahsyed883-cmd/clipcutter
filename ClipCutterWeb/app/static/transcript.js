(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const root = $("transcript-studio");
  if (!root) return;

  let csrf = null, refreshing = false, saving = false, paused = false;
  let jobs = [], editingName = null, editValue = "", confirmDeleteId = null;
  const expanded = new Set();
  const detailCache = new Map();
  const labels = {
    pending:"Pending",downloading:"Downloading audio",uploading:"Uploading to Groq",
    transcribing:"Transcribing",completed:"Completed",failed:"Failed",cancelled:"Cancelled"
  };

  async function api(path, method="GET", body) {
    const headers = {Accept:"application/json"};
    if (method !== "GET") {
      if (!csrf) {
        const token = await fetch("/api/v1/auth/csrf",{credentials:"same-origin",cache:"no-store"});
        if (!token.ok) throw Error("Session unavailable");
        csrf = (await token.json()).csrf_token;
      }
      headers["X-CSRF-Token"] = csrf;
      if (body !== undefined) headers["Content-Type"] = "application/json";
    }
    const response = await fetch("/api/v1/transcripts"+path,{
      method,headers,credentials:"same-origin",cache:"no-store",
      body:body===undefined?undefined:JSON.stringify(body)
    });
    if (!response.ok) {
      if ([401,403].includes(response.status)) csrf = null;
      const data = await response.json().catch(()=>({}));
      throw Error(typeof data.detail==="string"?data.detail:"Transcript request failed ("+response.status+")");
    }
    if (response.status === 204) return {};
    return response.json();
  }

  function button(label, action, className="studio-secondary") {
    const b=document.createElement("button");
    b.type="button";b.className=className;b.textContent=label;
    b.addEventListener("click",action);
    return b;
  }

  function jobTitle(job) {
    if (job.name) return job.name;
    try {
      const url=new URL(job.source);
      const id=url.searchParams.get("v")||url.pathname.replace(/^\/+/,"");
      return /^[A-Za-z0-9_-]{11}$/.test(id)?id:"Transcript "+job.id.slice(0,8);
    } catch { return "Transcript "+job.id.slice(0,8); }
  }

  async function download(job,format) {
    const response=await fetch("/api/v1/transcripts/"+encodeURIComponent(job.id)+"/download?format="+format,{
      credentials:"same-origin",cache:"no-store"
    });
    if(!response.ok) {
      const data=await response.json().catch(()=>({}));
      throw Error(typeof data.detail==="string"?data.detail:"Download unavailable");
    }
    const url=URL.createObjectURL(await response.blob());
    const a=document.createElement("a");
    a.href=url;a.download=(jobTitle(job).replace(/[^A-Za-z0-9._-]+/g,"-").slice(0,60)||"transcript")+"."+format;
    document.body.append(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),60000);
  }

  function setStatus(message) { $("transcript-status").textContent=message||""; }

  async function renameJob(job) {
    try {
      await api("/"+encodeURIComponent(job.id)+"/name","PATCH",{name:editValue});
      editingName=null;editValue="";
      setStatus("Transcript renamed.");
      await refresh();
    } catch(error) { setStatus(error.message); }
  }

  async function deleteJob(job) {
    if (confirmDeleteId !== job.id) {
      confirmDeleteId = job.id;
      renderJobs();
      return;
    }
    try {
      await api("/"+encodeURIComponent(job.id),"DELETE");
      expanded.delete(job.id);detailCache.delete(job.id);confirmDeleteId=null;
      setStatus("Transcript deleted.");
      await refresh();
    } catch(error) { setStatus(error.message); }
  }

  async function cancelJob(job) {
    try {
      await api("/"+encodeURIComponent(job.id)+"/cancel","POST",{});
      setStatus("Queued transcript cancelled.");
      await refresh();
    } catch(error) { setStatus(error.message); }
  }

  async function retryJob(job) {
    try {
      await api("/"+encodeURIComponent(job.id)+"/retry","POST",{});
      setStatus("Transcript queued for retry.");
      await refresh();
    } catch(error) { setStatus(error.message); }
  }

  async function toggleTranscript(job, panel, viewButton) {
    if (expanded.has(job.id)) {
      expanded.delete(job.id);
      panel.hidden=true;
      viewButton.textContent="View Transcript";
      return;
    }
    try {
      let detail=detailCache.get(job.id);
      if (!detail) {
        detail=await api("/"+encodeURIComponent(job.id));
        detailCache.set(job.id,detail);
      }
      expanded.add(job.id);
      panel.querySelector("textarea").value=detail.transcript||"";
      const note=panel.querySelector(".transcript-detail-note");
      note.textContent=detail.segments.length
        ?detail.segments.length+" timestamped segments · Model: "+(detail.model||"Groq")
        :"Transcript text · Groq did not return segment timestamps";
      panel.hidden=false;
      viewButton.textContent="Hide Transcript";
    } catch(error) { setStatus(error.message); }
  }

  function renderJobs() {
    const list=$("transcript-jobs");
    list.replaceChildren();
    if (!jobs.length) {
      const empty=document.createElement("p");
      empty.className="studio-queue-empty studio-note";
      empty.textContent="No transcript requests yet. Paste a YouTube URL above to add the first job.";
      list.append(empty);
      return;
    }

    for (const job of jobs) {
      const card=document.createElement("article");
      card.className="transcript-job-card";
      card.dataset.jobId=job.id;

      const id=document.createElement("code");
      id.className="transcript-job-id";
      id.textContent=job.id.slice(0,8);

      const nameCell=document.createElement("div");
      nameCell.className="transcript-job-name";
      if (editingName===job.id) {
        const input=document.createElement("input");
        input.type="text";input.maxLength=120;input.value=editValue;
        input.setAttribute("aria-label","Transcript name");
        input.addEventListener("input",()=>{editValue=input.value;});
        const save=button("Save",()=>void renameJob(job));
        const cancel=button("Cancel",()=>{editingName=null;editValue="";renderJobs();});
        nameCell.append(input,save,cancel);
      } else {
        const title=document.createElement("strong");
        title.textContent=jobTitle(job);
        const rename=button("Rename",()=>{
          editingName=job.id;editValue=jobTitle(job);renderJobs();
          const input=list.querySelector('[data-job-id="'+job.id+'"] .transcript-job-name input');
          input?.focus();input?.select();
        });
        nameCell.append(title,rename);
      }

      const progressCell=document.createElement("div");
      progressCell.className="transcript-job-progress";
      const stage=document.createElement("strong");
      stage.textContent=labels[job.state]||job.state;
      progressCell.append(stage);
      if (job.progress!==null&&job.progress!==undefined) {
        const progress=document.createElement("progress");
        progress.max=100;progress.value=Math.max(0,Math.min(100,Number(job.progress)||0));
        progress.setAttribute("aria-label","Transcript progress");
        progressCell.append(progress);
        const percent=document.createElement("span");
        percent.className="transcript-progress-value";
        percent.textContent=Math.round(progress.value)+"%";
        progressCell.append(percent);
      }
      if (job.message) {
        const message=document.createElement("small");
        message.textContent=job.message;
        progressCell.append(message);
      }

      const actions=document.createElement("div");
      actions.className="transcript-job-actions";
      if (job.state==="completed") {
        const view=button(expanded.has(job.id)?"Hide Transcript":"View Transcript",()=>void toggleTranscript(job,detail,view));
        actions.append(view);
        actions.append(button("TXT",()=>void download(job,"txt").catch(e=>setStatus(e.message))));
        const srt=button("SRT",()=>void download(job,"srt").catch(e=>setStatus(e.message)));
        srt.disabled=!job.has_timestamps;
        srt.title=job.has_timestamps?"Download timestamped SRT":"Groq returned no segment timestamps";
        actions.append(srt);
        actions.append(button(confirmDeleteId===job.id?"Confirm Delete":"Delete",()=>void deleteJob(job),"studio-danger"));
      } else if (job.state==="failed") {
        actions.append(button("Retry",()=>void retryJob(job)));
        actions.append(button(confirmDeleteId===job.id?"Confirm Delete":"Delete",()=>void deleteJob(job),"studio-danger"));
      } else if (job.state==="pending") {
        actions.append(button("Cancel",()=>void cancelJob(job),"studio-danger"));
      } else if (job.state==="cancelled") {
        actions.append(button(confirmDeleteId===job.id?"Confirm Delete":"Delete",()=>void deleteJob(job),"studio-danger"));
      } else {
        const working=button("Processing",()=>{}, "studio-secondary");
        working.disabled=true;actions.append(working);
      }

      if (confirmDeleteId===job.id) {
        actions.append(button("Keep",()=>{confirmDeleteId=null;renderJobs();}));
      }

      const row=document.createElement("div");
      row.className="transcript-job-row";
      row.append(id,nameCell,progressCell,actions);

      const detail=document.createElement("div");
      detail.className="transcript-job-detail";
      detail.hidden=!expanded.has(job.id);
      const note=document.createElement("p");
      note.className="studio-note transcript-detail-note";
      note.textContent="Loading transcript…";
      const textarea=document.createElement("textarea");
      textarea.rows=8;textarea.readOnly=true;
      textarea.setAttribute("aria-label","Transcript text");
      textarea.placeholder="Transcript text appears here";
      detail.append(note,textarea);

      card.append(row,detail);
      list.append(card);
      if (expanded.has(job.id)&&detailCache.has(job.id)) {
        const cached=detailCache.get(job.id);
        textarea.value=cached.transcript||"";
        note.textContent=cached.segments.length
          ?cached.segments.length+" timestamped segments · Model: "+(cached.model||"Groq")
          :"Transcript text · Groq did not return segment timestamps";
      }
    }
  }

  function renderMetrics() {
    const count=state=>jobs.filter(job=>job.state===state).length;
    const metrics=$("transcript-queue-metrics");
    metrics.replaceChildren();
    for (const [name,value] of [
      ["Pending",count("pending")],["Downloading",count("downloading")],
      ["Uploading",count("uploading")],["Transcribing",count("transcribing")],
      ["Completed",count("completed")],["Failed",count("failed")]
    ]) {
      const item=document.createElement("span");
      item.append(document.createTextNode(name+" "));
      const strong=document.createElement("strong");
      strong.textContent=String(value);
      item.append(strong);metrics.append(item);
    }
    $("transcript-queue-status").textContent=paused?"Paused":
      (count("downloading")+count("uploading")+count("transcribing")?"Running":
      (count("pending")?"Queued":"Idle"));
    $("transcript-pause").disabled=paused;
    $("transcript-resume").disabled=!paused;
  }

  async function refresh() {
    if (refreshing||document.hidden) return;
    refreshing=true;
    try {
      const data=await api("");
      jobs=data.jobs||[];paused=Boolean(data.paused);
      renderMetrics();renderJobs();
    } catch(error) { setStatus("Queue refresh failed: "+error.message); }
    finally { refreshing=false; }
  }

  $("transcript-form").addEventListener("submit",async event=>{
    event.preventDefault();
    if (saving) return;
    const field=$("transcript-source");
    const lines=field.value.split(/\\r?\\n/).map(value=>value.trim()).filter(Boolean);
    if (!lines.length) return;

    const unique=[],seen=new Set(),duplicates=[];
    for (const source of lines) {
      if (seen.has(source)) { duplicates.push(source); continue; }
      seen.add(source);unique.push(source);
    }
    if (unique.length>100) {
      setStatus("Please add no more than 100 unique URLs at a time.");
      return;
    }

    saving=true;
    const trigger=$("transcript-submit"),old=trigger.textContent;
    trigger.disabled=true;
    let added=0;
    const failed=[];
    try {
      for (let index=0;index<unique.length;index++) {
        const source=unique[index];
        trigger.textContent="Adding "+(index+1)+" of "+unique.length+"…";
        setStatus("Adding transcript "+(index+1)+" of "+unique.length+" to the queue…");
        try {
          await api("","POST",{source,request_id:crypto.randomUUID().replaceAll("-","")});
          added++;
        } catch(error) {
          failed.push({source,message:error.message});
          if (/queue limit reached/i.test(error.message)) {
            for (const remaining of unique.slice(index+1)) failed.push({source:remaining,message:"Not added because the queue is full"});
            break;
          }
        }
      }

      const failedSources=new Set(failed.map(item=>item.source));
      field.value=lines.filter(source=>failedSources.has(source)).join("\\n");
      const duplicateNote=duplicates.length?" Skipped "+duplicates.length+" duplicate line(s).":"";
      if (failed.length) {
        const first=failed[0].message;
        setStatus("Added "+added+" of "+unique.length+" URL(s). "+failed.length+" could not be added; those lines remain in the box. "+first+duplicateNote);
      } else {
        setStatus("Added "+added+" transcript job(s) to the queue."+duplicateNote);
      }
      await refresh();
      if (!failed.length) field.focus();
    } finally {
      saving=false;
      trigger.disabled=false;
      trigger.textContent=old;
    }
  });

  $("transcript-pause").addEventListener("click",async()=>{
    try { await api("/queue/pause","POST",{});await refresh(); }
    catch(error) { setStatus(error.message); }
  });
  $("transcript-resume").addEventListener("click",async()=>{
    try { await api("/queue/resume","POST",{});await refresh(); }
    catch(error) { setStatus(error.message); }
  });

  refresh();
  const timer=setInterval(refresh,5000);
  window.addEventListener("pagehide",()=>clearInterval(timer),{once:true});
})();
