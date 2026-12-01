(() => {
 const $=id=>document.getElementById(id), root=$("studio"), form=$("studio-form"), kind=root.dataset.kind;
 let csrf=null, key=null, lastPayload=null, saving=false, refreshing=false, selected=null, seq=0;
 const status=$("studio-status");
 const busyControls=new WeakMap();
 function spin(el,label){
   if(busyControls.has(el))return false;
   busyControls.set(el,el.textContent);el.setAttribute("aria-busy","true");el.textContent=label;el.disabled=true;return true;
 }
 function unspin(el,disabled=false){
   if(!busyControls.has(el))return;
   el.textContent=busyControls.get(el);busyControls.delete(el);el.removeAttribute("aria-busy");el.disabled=disabled;
 }
 async function downloadFile(url,name,trigger,note){
   if(!spin(trigger,"Downloading…"))return;
   try{
     const response=await fetch(url,{credentials:"same-origin",cache:"no-store"});
     if(!response.ok){const body=await response.json().catch(()=>({}));throw Error(body.detail||"Download unavailable");}
     const blob=URL.createObjectURL(await response.blob()),a=document.createElement("a");
     a.href=blob;a.download=name;document.body.append(a);a.click();a.remove();
     setTimeout(()=>URL.revokeObjectURL(blob),60000);
   }catch(err){note.textContent=err.message;}
   finally{unspin(trigger);}
 }
 const jobLabels=new Map(), latestJobs=new Map();
 function displayJobId(job){
   if(job.batch_name)return job.batch_name;
   if(job.input?.source_kind==="youtube"){
     try{
       const source=new URL(job.input.source);
       const id=source.searchParams.get("v");
       if(source.hostname==="www.youtube.com"&&source.pathname==="/watch"&&/^[A-Za-z0-9_-]{11}$/.test(id||""))return id;
     }catch{}
   }
   return job.id.slice(0,8);
 }
 const extras=new Set();
 let defaultsReady=kind!=="extractor";
 form.addEventListener("invalid",e=>{const section=e.target.closest("details");if(section)section.open=true;},true);
 function setView(view){
   if(kind==="extractor"&&view==="queue")view="new";
   root.querySelectorAll("[data-view]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.view===view)));
   root.querySelectorAll("[data-panel]").forEach(p=>p.hidden=(p.dataset.panel!==view&&!(kind==="extractor"&&view==="new"&&p.dataset.panel==="queue"))||(p.hasAttribute("data-extra")&&!extras.has(p.id)));
   if(view!=="results"){$("output-preview").pause();$("review-video")?.pause();}
 }
 root.querySelectorAll("[data-view]").forEach(b=>b.onclick=()=>setView(b.dataset.view));
 if(kind!=="extractor")$("result-request").onchange=()=>{const id=$("result-request").value;if(id)showOutputs(id);else{selected=null;++seq;if(kind==="extractor")$("output-controls").hidden=true;$("person-results").replaceChildren();$("output-list").replaceChildren();const video=$("output-preview");video.pause();video.removeAttribute("src");video.load();video.hidden=true;$("output-status").textContent="Select a request.";}};
 const put=(tag,text)=>{const e=document.createElement(tag);e.textContent=text;return e;};
 async function api(path,method="GET",body,base="/api/v1/studio"){
   const headers={Accept:"application/json"};
   if(method!=="GET"){
     if(!csrf){const r=await fetch("/api/v1/auth/csrf",{cache:"no-store"});if(!r.ok)throw Error("Session unavailable");csrf=(await r.json()).csrf_token;}
     headers["X-CSRF-Token"]=csrf;headers["Content-Type"]="application/json";
   }
   const r=await fetch(base+path,{method,headers,credentials:"same-origin",cache:"no-store",body:body===undefined?undefined:JSON.stringify(body)});
   if(!r.ok){if(r.status===401||r.status===403)csrf=null;const b=await r.json().catch(()=>({}));throw Error(Array.isArray(b.detail)?b.detail.map(x=>x.msg).join("; "):b.detail||"Request failed ("+r.status+")");}
   return r.json();
 }
 function fields(parent,labels,defaults,max){
   if(parent.children.length>=max)return;
   const row=document.createElement("div");row.className="studio-fields";
   labels.forEach((text,i)=>{const label=put("label",text),input=document.createElement("input");input.type="number";input.min="0";input.step=".001";input.required=true;input.value=defaults[i];label.append(input);row.append(label);});
   const remove=put("button","Remove");remove.type="button";remove.className="studio-secondary";remove.onclick=()=>row.remove();row.append(remove);parent.append(row);
 }
 const values=id=>Array.from($(id).children).map(r=>Array.from(r.querySelectorAll("input")).map(i=>Number(i.value)));
 if(kind==="extractor"){
   const mode=form.elements.mode;
   const sync=()=>{const manual=mode.value==="manual";$("manual-ranges").hidden=!manual;$("range-list").querySelectorAll("input").forEach(i=>i.disabled=!manual);};
   $("add-range").onclick=()=>fields($("range-list"),["Start (s)","End (s)"],[0,2],1000);
   $("add-range").click();mode.onchange=sync;sync();
 }else $("add-region").onclick=()=>fields($("region-list"),["X","Y","Width","Height"],[0,0,.25,.25],32);
 let preferenceWrite=Promise.resolve();
 function rememberPreferences(){
   if(!defaultsReady)return;
   const value={cut_mode:form.elements.cut_mode.value,include_audio:form.elements.include_audio.value==="true",auto_approve_export:form.elements.auto_approve_export.value==="true"};
   preferenceWrite=preferenceWrite.then(()=>api("/extractor-preferences","POST",value)).catch(err=>{status.textContent="Could not save preferences: "+err.message;});
 }
 if(kind==="extractor")for(const k of ["cut_mode","include_audio","auto_approve_export"])form.elements[k].addEventListener("change",()=>{syncSource();rememberPreferences();});
 function syncSource(){
   let yt=false;try{yt=["www.youtube.com","youtube.com","m.youtube.com","youtu.be"].includes(new URL(form.elements.source.value.trim()).hostname);}catch{}
   if(kind==="extractor"){
     const audio=form.elements.include_audio;
     const note=$("source-note");
     note.hidden=!yt;
     note.textContent=audio.value==="true"?"YouTube: video + audio (up to 1080p).":"YouTube: video only (up to 1080p).";
   }
 }
 form.elements.source.addEventListener("input",syncSource);syncSource();
 async function uploadRequest(p,files){
   if(!csrf){const r=await fetch("/api/v1/auth/csrf",{cache:"no-store"});if(!r.ok)throw Error("Session unavailable");csrf=(await r.json()).csrf_token;}
   const body=new FormData();body.append("payload",JSON.stringify(p));files.forEach(f=>body.append("images",f));
   return new Promise((resolve,reject)=>{
     const xhr=new XMLHttpRequest();xhr.open("POST","/api/v1/studio/requests/upload");xhr.setRequestHeader("X-CSRF-Token",csrf);xhr.setRequestHeader("Accept","application/json");
     xhr.upload.onprogress=e=>{if(e.lengthComputable)status.textContent="Uploading references: "+Math.round(e.loaded/e.total*100)+"%";};
     xhr.onload=()=>{let data;try{data=JSON.parse(xhr.responseText);}catch{data={};}if(xhr.status===201)resolve(data);else{if([401,403].includes(xhr.status))csrf=null;reject(Error(typeof data.detail==="string"?data.detail:"Upload failed ("+xhr.status+")"));}};
     xhr.onerror=()=>reject(Error("Reference upload interrupted"));xhr.send(body);
   });
 }
 function payload(){
   const f=new FormData(form), get=k=>f.get(k), num=k=>Number(get(k)), bool=k=>get(k)==="true", opt=k=>String(get(k)||"").trim()||null;
   const input={source:String(get("source")).trim(),source_kind:"auto",output_folder:opt("output_folder")};
   let settings={kind,reference_link:null};
   if(kind==="extractor")Object.assign(settings,{mode:get("mode"),threshold:num("threshold"),scan_quality:get("scan_quality"),gpu_clip_extraction:false,auto_approve_export:bool("auto_approve_export"),cut_mode:get("cut_mode"),stitched:false,include_audio:bool("include_audio"),quality:100,max_short_side:0,framing:"whole",ranges:get("mode")==="manual"?values("range-list").map(([a,b])=>({start_ms:Math.round(a*1000),end_ms:Math.round(b*1000)})):[],minimum_ms:null,maximum_ms:null});
   else Object.assign(settings,{sample_interval_ms:num("sample_interval_ms"),similarity_threshold:num("similarity_threshold"),dominant_face_ratio:num("dominant_face_ratio"),ignore_background_faces:form.elements.ignore_background_faces.checked,ignore_static_faces:form.elements.ignore_static_faces.checked,ignore_regions:values("region-list").map(([x,y,w,h])=>({x,y,w,h}))});
   return {input,settings};
 }
 form.addEventListener("submit",async e=>{
   e.preventDefault();if(saving||libraryBusy||!defaultsReady)return;
   syncSource();const p=payload();if(kind==="extractor"&&!p.settings.gpu_clip_extraction&&p.settings.framing!=="whole"){status.textContent="VPS extraction supports Whole picture only. Enable GPU for person framing.";return;}
   const chosen=kind==="extractor"?selectedIdentity:null;
   if(kind==="extractor"&&!chosen&&p.settings.mode==="reference"){status.textContent="Choose or upload a reference image.";return;}
   const fingerprint=JSON.stringify([p,chosen?.id||null]);
   if(lastPayload!==fingerprint||!key){key=crypto.randomUUID().replaceAll("-","");lastPayload=fingerprint;}
   saving=true;spin($("save-request"),"Saving…");status.textContent="Saving request…";
   try{const r=chosen?await api("/identity-requests","POST",{identity_id:chosen.id,request:{...p,request_id:key}}):await api("/requests","POST",{...p,request_id:key});status.textContent="Saved "+displayJobId(r)+" — "+r.message;key=null;lastPayload=null;if(kind==="extractor"&&form.elements.source.value.trim()===p.input.source){form.elements.source.value="";syncSource();}setView("queue");if(kind==="extractor")form.elements.source.focus();await refresh();}
   catch(err){status.textContent=err.message;}finally{saving=false;unspin($("save-request"),libraryBusy||!defaultsReady);}
 });
 let selectedIdentity=null,libraryItems=[],libraryBusy=false;
 function button(label,fn){const b=put("button",label);b.type="button";b.className="studio-secondary";b.onclick=fn;return b;}
 async function loadLibrary(preferred=selectedIdentity?.id||""){
   libraryItems=(await api("/identities")).identities.filter(item=>item.images.length);
   const select=$("saved-reference");
   select.replaceChildren(new Option("Choose saved reference",""));
   for(const item of libraryItems){
     const name=item.images.length===1&&item.name!==item.images[0].name?item.images[0].name+" ("+item.name+")":item.name+(item.images.length>1?" · "+item.images.length+" images":"");
     select.add(new Option(name,item.id));
   }
   select.value=preferred;
   chooseReference();
 }
 function chooseReference(){
   selectedIdentity=libraryItems.find(x=>x.id===$("saved-reference").value)||null;
   $("reference-library-summary").textContent=selectedIdentity?selectedIdentity.images.length+" reference image"+(selectedIdentity.images.length===1?"":"s")+" · "+selectedIdentity.slug+"_###.mp4 naming":"";
   $("reference-delete").hidden=!selectedIdentity;
   $("reference-delete-confirm").hidden=$("reference-delete-cancel").hidden=true;
 }
 let renameTarget=null,renameBusy=false;
 function openBatchRename(job){
   job=latestJobs.get(job.id)||job;
   renameTarget=job.id;
   const dialog=$("batch-rename-dialog"),input=$("batch-rename-name");
   input.value=job.batch_name||displayJobId(job);
   $("batch-rename-note").textContent="Clear the name to restore the original video or request ID.";
   dialog.showModal();input.focus();input.select();
 }
 if(kind==="extractor"){
   const dialog=$("batch-rename-dialog"),form=$("batch-rename-form"),save=$("batch-rename-save"),cancel=$("batch-rename-cancel");
   cancel.onclick=()=>{if(!renameBusy)dialog.close();};
   dialog.addEventListener("cancel",e=>{if(renameBusy)e.preventDefault();});
   form.addEventListener("submit",async e=>{
     e.preventDefault();if(renameBusy||!renameTarget)return;
     renameBusy=true;spin(save,"Saving…");cancel.disabled=true;
     try{
       const data=await api("/requests/"+renameTarget+"/batch-name","PATCH",{name:$("batch-rename-name").value.trim()});
       const job=latestJobs.get(renameTarget);
       if(job){job.batch_name=data.batch_name;jobLabels.set(job.id,displayJobId(job));}
       dialog.close();status.textContent="Batch name saved.";await refresh();
     }catch(err){$("batch-rename-note").textContent=err.message;}
     finally{renameBusy=false;unspin(save);cancel.disabled=false;}
   });
 }
 function referenceBusy(busy){
   libraryBusy=busy;
   for(const id of ["saved-reference","reference-browse","reference-delete","reference-delete-confirm","reference-delete-cancel"])$(id).disabled=busy;
   $("save-request").disabled=busy||saving||!defaultsReady;
 }
 if(kind==="extractor"){
   const input=$("reference-files"),note=$("reference-library-summary");
   $("saved-reference").onchange=chooseReference;
   $("reference-browse").onclick=()=>{if(!saving&&!libraryBusy)input.click();};
   input.onchange=async()=>{
     const file=input.files[0];input.value="";
     if(!file||saving||libraryBusy)return;
     if(!file.size||file.size>10*1024**2||!/\.(jpe?g|png|webp)$/i.test(file.name)){status.textContent="Choose a JPG, PNG or WEBP image up to 10 MiB.";return;}
     referenceBusy(true);
     try{
       const result=await uploadRequest({library_action:"save_reference"},[file]);
       await loadLibrary(result.id);
       status.textContent=(result.reused?"Reference already saved: ":"Reference saved: ")+result.filename;
     }catch(e){status.textContent=e.message;}finally{referenceBusy(false);}
   };
   $("reference-delete").onclick=()=>{if(saving||libraryBusy||!selectedIdentity)return;$("reference-delete").hidden=true;$("reference-delete-confirm").hidden=$("reference-delete-cancel").hidden=false;note.textContent="Remove saved reference? Existing requests are unchanged.";};
   $("reference-delete-cancel").onclick=chooseReference;
   $("reference-delete-confirm").onclick=async()=>{
     if(saving||libraryBusy||!selectedIdentity)return;
     const id=selectedIdentity.id;referenceBusy(true);spin($("reference-delete-confirm"),"Deleting…");
     try{await api("/identities/"+id,"DELETE");await loadLibrary("");status.textContent="Saved reference removed.";}
     catch(e){status.textContent=e.message;chooseReference();}finally{unspin($("reference-delete-confirm"));referenceBusy(false);}
   };
 }
 function outputSelection(){return [...$("output-list").querySelectorAll("input[data-output]:checked")].map(x=>x.value);}
 async function manageOutput(job,data){
   const note=$("output-status"),trigger=$("output-delete-selected");if(!spin(trigger,"Deleting…"))return;try{await api("/requests/"+job+"/outputs/manage","POST",data);if(selected===job)await showOutputs(job);await refresh();}catch(e){note.textContent=e.message;}finally{unspin(trigger);}
 }
 async function downloadZip(job,all=false,trigger=$("output-zip")){
   const note=all?$("output-job-status"):$("output-status");
   if(!spin(trigger,"Downloading…"))return;
   try{
     const ids=all?(await api("/requests/"+job+"/outputs")).outputs.filter(f=>f.media_type==="video/mp4").map(f=>f.id||f.name):outputSelection();
     if(!ids.length){note.textContent="No clips selected or available.";return;}
     if(!csrf){const r=await fetch("/api/v1/auth/csrf",{cache:"no-store"});if(!r.ok)throw Error("Session unavailable");csrf=(await r.json()).csrf_token;}
     note.textContent="Preparing ZIP…";
     const r=await fetch("/api/v1/studio/requests/"+job+"/outputs/zip",{method:"POST",headers:{"X-CSRF-Token":csrf,"Content-Type":"application/json"},body:JSON.stringify({ids}),credentials:"same-origin"});
     if(!r.ok){const d=await r.json().catch(()=>({}));throw Error(d.detail||"ZIP unavailable");}
     const url=URL.createObjectURL(await r.blob()),a=put("a","Download");a.href=url;a.download="clips-"+job.slice(0,8)+".zip";document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);note.textContent="ZIP prepared.";
   }catch(e){note.textContent=e.message;}finally{unspin(trigger);}
 }
 if(kind==="extractor"){
   $("output-select-all").onclick=()=>$("output-list").querySelectorAll("input[data-output]").forEach(x=>x.checked=true);
   $("output-deselect-all").onclick=()=>$("output-list").querySelectorAll("input[data-output]").forEach(x=>x.checked=false);
   $("output-delete-selected").onclick=()=>{const ids=outputSelection();if(selected&&ids.length)manageOutput(selected,{action:"delete",ids});else $("output-status").textContent="Select clips first.";};
   $("output-zip").onclick=()=>{if(selected)downloadZip(selected);};
 }
 let thumbsObserver=null,reviewDuration=0;
 function updateOutputView(){
   if(kind!=="extractor")return;
   const list=$("output-list"),grid=$("output-view").value==="grid";
   thumbsObserver?.disconnect();thumbsObserver=null;
   list.classList.toggle("studio-outputs-grid",grid);
   const thumbs=list.querySelectorAll("video[data-thumb]");
   for(const v of thumbs){
     v.hidden=!grid;
     if(!grid){v.pause();v.removeAttribute("src");v.load();}
   }
   if(!grid)return;
   const load=v=>{if(!v.hasAttribute("src"))v.src=v.dataset.thumb+"#t=0.1";};
   if("IntersectionObserver" in window){
     const observer=new IntersectionObserver(entries=>{for(const e of entries)if(e.isIntersecting){load(e.target);observer.unobserve(e.target);}});
     thumbsObserver=observer;thumbs.forEach(v=>observer.observe(v));
   }else Array.from(thumbs).slice(0,12).forEach(load);
 }
 function resetReviewPreview(){
   const video=$("review-video");if(!video)return;
   video.pause();video.removeAttribute("src");video.load();video.hidden=true;
   reviewDuration=0;$("review-seek").disabled=true;$("review-seek").value=0;
   $("review-position").textContent="0.00 s";$("review-timeline").replaceChildren();
   $("review-preview-note").textContent="";
 }
 function drawReviewTimeline(){
   const line=$("review-timeline");if(!line)return;
   line.replaceChildren();if(!reviewDuration)return;
   for(const [a,b] of values("review-ranges")){
     if(!Number.isFinite(a)||!Number.isFinite(b)||a<0||b<=a||b>reviewDuration)continue;
     const seg=button(a.toFixed(2)+"–"+b.toFixed(2),()=>{
       const v=$("review-video");if(v.readyState>=1)v.currentTime=a;
     });
     seg.className="studio-timeline-range";
     seg.style.left=(100*a/reviewDuration)+"%";
     seg.style.width=(100*(b-a)/reviewDuration)+"%";
     seg.title=a.toFixed(2)+"–"+b.toFixed(2)+" s";seg.setAttribute("aria-label","Seek to "+seg.title);
     line.append(seg);
   }
 }
 if(kind==="extractor"){
   $("output-view").onchange=updateOutputView;
   const v=$("review-video"),seek=$("review-seek");
   seek.oninput=()=>{if(v.readyState>=1)v.currentTime=Number(seek.value);};
   v.onloadedmetadata=()=>{seek.disabled=false;};
   v.ontimeupdate=()=>{seek.value=Math.min(reviewDuration,v.currentTime);$("review-position").textContent=v.currentTime.toFixed(2)+" s";};
   v.onerror=()=>{if(!v.hasAttribute("src"))return;seek.disabled=true;$("review-preview-note").textContent="Browser preview unavailable; ranges remain editable.";};
   $("review-ranges").addEventListener("input",drawReviewTimeline);
   $("review-ranges").addEventListener("click",drawReviewTimeline);
 }
 async function showOutputs(job){
   resetReviewPreview();thumbsObserver?.disconnect();thumbsObserver=null;
   if(kind==="extractor"&&!mountOutputJob(job)){setView("results");return;}
   selected=job;const stamp=++seq;extras.delete("review-panel");setView("results");
   if(kind!=="extractor")$("result-request").value=job;$("person-results").replaceChildren();
   const list=$("output-list"), video=$("output-preview");if(kind==="extractor")$("output-controls").hidden=true;
   video.pause();video.removeAttribute("src");video.load();video.hidden=true;list.replaceChildren();$("output-status").textContent="Loading…";
   try{const data=await api("/requests/"+job+"/outputs");if(stamp!==seq)return;
     const clips=data.outputs.filter(f=>f.media_type==="video/mp4"),known=clips.every(f=>Number.isFinite(f.duration_ms));
     $("output-status").textContent=data.outputs.length?(kind==="extractor"?(data.identity?data.identity+" · ":"")+clips.length+" clips"+(known&&clips.length?" · "+(clips.reduce((n,f)=>n+f.duration_ms,0)/1000).toFixed(2)+" seconds":"")+" · ":"")+"Verified files for "+(jobLabels.get(job)||job.slice(0,8)):"No verified outputs available for this request.";
     if(kind==="extractor"){$("output-controls").hidden=!clips.length;$("output-delete-selected").disabled=!data.editable;}
     for(const file of data.outputs){const row=put("div","");row.className="studio-output";const id=file.id||file.name;
       if(kind==="extractor"&&file.media_type==="video/mp4"){const check=document.createElement("input");check.type="checkbox";check.dataset.output="";check.value=id;check.setAttribute("aria-label","Select "+file.name);row.append(check);}
       row.append(put("span",file.name+" · "+(file.size/1024**2).toFixed(2)+" MiB"+(Number.isFinite(file.duration_ms)?" · "+(file.duration_ms/1000).toFixed(2)+" s":"")));
       const href="/api/v1/studio/requests/"+job+"/outputs/"+encodeURIComponent(id),a=put("a","Download");a.href=href;a.addEventListener("click",event=>{event.preventDefault();void downloadFile(href,file.name,a,$("output-status"));});row.append(a);
       if(file.media_type==="video/mp4"){
         const preview=()=>{video.src=href+"?preview=true";video.hidden=false;video.scrollIntoView({block:"nearest"});};
         if(kind==="extractor"){
           const thumb=document.createElement("video");thumb.className="studio-clip-thumb";thumb.dataset.thumb=href+"?preview=true";thumb.preload="metadata";thumb.muted=true;thumb.playsInline=true;thumb.hidden=true;thumb.setAttribute("aria-label","Preview "+file.name);thumb.onclick=preview;row.prepend(thumb);
         }
         row.append(button("Preview",preview));
         if(kind==="extractor"&&data.editable)row.append(button("Delete",()=>manageOutput(job,{action:"delete",ids:[id]})));
       }list.append(row);}
     if(kind==="extractor")updateOutputView();
     if(kind==="analyzer"&&data.outputs.some(f=>f.name==="analysis.json"))await showPeople(job,stamp);
   }catch(err){if(stamp===seq)$("output-status").textContent=err.message;}
 }
 async function showPeople(job,stamp){
   const pane=$("person-results");
   try{
     const r=await fetch("/api/v1/studio/requests/"+job+"/outputs/analysis.json",{credentials:"same-origin",cache:"no-store"});
     if(!r.ok)throw Error("Analysis summary unavailable");
     const data=await r.json();if(stamp!==seq)return;
     if(!Array.isArray(data.people))throw Error("Invalid analysis summary");
     pane.append(put("h3","Detected persons: "+data.people.filter(p=>!p.filtered).length));
      if(Number.isFinite(data.dominant_face_ratio))pane.append(put("p","Dominant area ratio: "+data.dominant_face_ratio+"x · Timelines are sample-based estimates."));
      for(const [reason,ranges] of Object.entries(data.excluded_intervals||{})){if(!Array.isArray(ranges))continue;const detail=document.createElement("details");detail.append(put("summary",reason.replaceAll("_"," ")+": "+ranges.length+" excluded ranges"));for(const range of ranges)if(Array.isArray(range)&&range.length===2&&range.every(Number.isFinite))detail.append(put("div",range[0].toFixed(2)+" – "+range[1].toFixed(2)+" s"));pane.append(detail);}
     if(!data.people.length)pane.append(put("p","No persons detected."));
     const canExtract=data.timeline_precision==="sample-cell estimate";
     const options=document.createElement("div");options.className="studio-grid";
     function choice(label,values){const l=put("label",label),s=document.createElement("select");for(const [name,value] of values)s.add(new Option(name,value));l.append(s);options.append(l);return s;}
     const gpu=choice("Extraction",[["GPU","true"],["VPS CPU","false"]]);
     const stitched=choice("Output",[["Separate clips","false"],["Stitched video","true"]]);
     const audio=choice("Audio",[["Include","true"],["Remove","false"]]);
     const size=choice("Size limit",[["Original","0"],["720","720"],["1080","1080"],["1440","1440"]]);
     const qualityLabel=put("label","Quality (%)"),quality=document.createElement("input");quality.type="number";quality.min="50";quality.max="100";quality.value="100";qualityLabel.append(quality);options.append(qualityLabel);
     const folderLabel=put("label","Output Drive folder (optional)"),folder=document.createElement("input");folder.type="url";folder.maxLength=2048;folderLabel.append(folder);options.append(folderLabel);
     if(canExtract&&data.people.some(p=>!p.filtered&&Array.isArray(p.segments)&&p.segments.length)){
       const source=await api("/requests/"+job);if(stamp!==seq)return;
       if(source.input.source_kind==="youtube"){audio.value="false";audio.disabled=true;}
       pane.append(put("h3","Extract accepted timelines"),put("p","Exact cut · Whole picture · Verified VPS source reused. No repeat scan."),options);
     }
     for(const p of data.people){
       const segs=Array.isArray(p.segments)?p.segments.filter(x=>Array.isArray(x)&&x.length===2&&x.every(Number.isFinite)&&x[1]>=x[0]):[];
       const duration=segs.reduce((n,x)=>n+x[1]-x[0],0);
       const row=put("div","");row.className="studio-output";
       if(typeof p.thumbnail==="string"&&/^person_\d{3}\.jpg$/.test(p.thumbnail)){const img=document.createElement("img");img.className="studio-person-thumb";img.alt="Representative thumbnail";img.loading="lazy";img.src="/api/v1/studio/requests/"+job+"/outputs/"+encodeURIComponent(p.thumbnail)+"?preview=true";row.append(img);}
        row.append(put("strong",String(p.name||p.id||"Person")),put("span",p.filtered?"Filtered":"Appearance: "+duration.toFixed(2)+" s"),put("span",segs.length+" ranges"));
        if(Number.isFinite(data.duration)&&data.duration>0&&segs.length){const line=put("div","");line.className="studio-person-timeline";for(const [a,b] of segs){const seg=put("span","");seg.style.left=(100*a/data.duration)+"%";seg.style.width=(100*(b-a)/data.duration)+"%";seg.title=a.toFixed(2)+" – "+b.toFixed(2)+" s";line.append(seg);}row.append(line);}
       if(segs.length){const detail=document.createElement("details");detail.append(put("summary","Appearance ranges"));for(const [a,b] of segs)detail.append(put("div",a.toFixed(2)+" – "+b.toFixed(2)+" s"));row.append(detail);}
       if(canExtract&&!p.filtered&&segs.length&&typeof p.id==="string"){
         let requestKey=null,fingerprint=null;
         const note=put("span","");note.setAttribute("role","status");
         const extract=button("Extract Clips",async()=>{
           if(!quality.checkValidity()||!folder.checkValidity()){note.textContent="Check quality and output folder.";return;}
           const payload={gpu_clip_extraction:gpu.value==="true",stitched:stitched.value==="true",include_audio:audio.value==="true",quality:Number(quality.value),max_short_side:Number(size.value),output_folder:folder.value.trim()||null};
           const current=JSON.stringify(payload);if(current!==fingerprint||!requestKey){requestKey=crypto.randomUUID().replaceAll("-","");fingerprint=current;}
           extract.disabled=true;note.textContent="Verifying retained source…";
           try{const result=await api("/requests/"+job+"/persons/"+encodeURIComponent(p.id)+"/extract","POST",{...payload,request_id:requestKey});note.textContent="Queued: "+result.id.slice(0,8)+" · Open Clip Extractor queue.";}
           catch(e){note.textContent=e.message;}finally{extract.disabled=false;}
         });row.append(extract,note);
       }
       pane.append(row);
     }
   }catch(e){if(stamp===seq)pane.textContent=e.message;}
 }
 async function showReview(job){
   resetReviewPreview();thumbsObserver?.disconnect();thumbsObserver=null;
   const pane=$("review-panel"), rows=$("review-ranges"), note=$("review-status"), approve=$("review-approve");
   if(kind==="extractor")collapseOutputJob();else{selected=null;$("result-request").value="";}$("person-results").replaceChildren();$("output-list").replaceChildren();const video=$("output-preview");video.pause();video.removeAttribute("src");video.load();video.hidden=true;$("output-status").textContent="Select a completed request to inspect its outputs.";
   extras.add("review-panel");if(kind==="extractor")$("output-controls").hidden=true;setView("results");rows.replaceChildren();note.textContent="Loading scan…";approve.disabled=true;
   const stamp=++seq;
   try{
     const data=await api("/requests/"+job+"/review");if(stamp!==seq)return;
     note.textContent="Source duration: "+(data.duration_ms/1000)+" s. Review the start/end times. "+(data.ready_for_approval?"":"Waiting for verified scan acknowledgement.");
     for(const r of data.ranges)fields(rows,["Start (s)","End (s)"],[r.start_ms/1000,r.end_ms/1000],1000);
     if(kind==="extractor"){
       reviewDuration=data.duration_ms/1000;$("review-seek").max=reviewDuration;
       const v=$("review-video");v.hidden=!data.ready_for_approval;
       if(data.ready_for_approval){v.src="/api/v1/studio/requests/"+job+"/review/source";v.preload="metadata";}
       else $("review-preview-note").textContent="Waiting for verified scan acknowledgement.";
       drawReviewTimeline();
     }
     $("review-add").onclick=()=>{fields(rows,["Start (s)","End (s)"],[0,Math.min(2,data.duration_ms/1000)],1000);drawReviewTimeline();};
     approve.disabled=!data.ready_for_approval;
     approve.onclick=async()=>{
       if(!spin(approve,"Approving…"))return;
       let approved=false;
       try{
         const ranges=values("review-ranges").map(([a,b])=>({start_ms:Math.round(a*1000),end_ms:Math.round(b*1000)}));
         if(!ranges.length||ranges.some(r=>!Number.isFinite(r.start_ms)||!Number.isFinite(r.end_ms)||r.start_ms<0||r.end_ms<=r.start_ms||r.end_ms>data.duration_ms))throw Error("Enter valid source ranges");
         await api("/requests/"+job+"/review","POST",{scan_sha256:data.scan_sha256,ranges});
         approved=true;resetReviewPreview();note.textContent="Approved; export queued.";await refresh();
       }catch(e){note.textContent=e.message;}finally{unspin(approve,approved);}
     };
   }catch(e){note.textContent=e.message;}
 }
 async function showBatch(job){
   const pane=$("batch-panel"), rows=$("batch-members");extras.add("batch-panel");setView("queue");rows.replaceChildren();
   try{
     const data=await api("/requests/"+job+"/batch");
     for(const member of data.requests){
       const row=put("div","");row.className="studio-output";
       row.append(put("span",member.ordinal+". "+member.label+" — "+member.state));
       if(kind!=="extractor"||member.state==="completed")row.append(button("Outputs",()=>showOutputs(member.id)));
       if(member.state==="review")row.append(button("Review",()=>showReview(member.id)));
       rows.append(row);
     }
   }catch(e){rows.textContent=e.message;}
 }
 const deleting=new Set(), deleted=new Set(), outputJobRows=new Map();
 function collapseOutputJob(){
   if(kind!=="extractor")return;
   ++seq;selected=null;thumbsObserver?.disconnect();thumbsObserver=null;
   const video=$("output-preview");video.pause();video.removeAttribute("src");video.load();video.hidden=true;
   $("output-list").replaceChildren();$("output-controls").hidden=true;
   $("output-parking").append($("output-job-detail"));
   for(const row of outputJobRows.values()){row.body.hidden=true;row.toggle.setAttribute("aria-expanded","false");}
 }
 function mountOutputJob(job){
   const row=outputJobRows.get(job);
   if(!row){$("output-job-status").textContent="Completed job not available. Refresh the page.";return false;}
   for(const item of outputJobRows.values()){item.body.hidden=item!==row;item.toggle.setAttribute("aria-expanded",String(item===row));}
   row.body.append($("output-job-detail"));
   return true;
 }
 let bulkMode=null,bulkSnapshot=null,bulkBusy=false,bulkSeq=0;
 if(kind==="extractor"){
   const dialog=$("output-bulk-dialog"),note=$("output-bulk-note"),submit=$("output-bulk-submit"),cancel=$("output-bulk-cancel");
   async function openBulk(mode){
     if(bulkBusy)return;
     const sequence=++bulkSeq;bulkMode=mode;bulkSnapshot=null;
     $("output-bulk-title").textContent=mode==="download"?"Download All Outputs":"Delete All Outputs";
     $("output-bulk-layout").hidden=mode!=="download";
     submit.textContent=mode==="download"?"Download":"Delete All";
     submit.className=mode==="delete"?"studio-danger":"";
     submit.disabled=true;note.textContent="Checking completed outputs…";dialog.showModal();
     try{
       const summary=await api("/outputs/bulk");
       if(sequence!==bulkSeq||!dialog.open)return;
       bulkSnapshot=summary;
       if(mode==="download"){
         note.textContent=summary.clips+" clips across "+summary.jobs+" completed jobs. Choose a ZIP layout.";
         submit.disabled=!summary.clips;
       }else{
         note.textContent="Permanently delete "+summary.delete_jobs+" completed jobs and their local clips? Active jobs, saved references and cloud originals are unchanged."+(summary.held_jobs?" "+summary.held_jobs+" completed jobs still awaiting acknowledgement will be retained.":"");
         submit.disabled=!summary.delete_jobs;
       }
     }catch(e){if(sequence===bulkSeq)note.textContent=e.message;}
   }
   $("output-download-all").onclick=()=>openBulk("download");
   $("output-delete-all").onclick=()=>openBulk("delete");
   cancel.onclick=()=>{if(!bulkBusy){++bulkSeq;dialog.close();}};
   dialog.addEventListener("cancel",e=>{if(bulkBusy)e.preventDefault();else ++bulkSeq;});
   $("output-bulk-form").addEventListener("submit",async e=>{
     e.preventDefault();if(bulkBusy||!bulkSnapshot||submit.disabled)return;
     if(bulkMode==="download"){
       const layout=new FormData(e.currentTarget).get("zip_layout");
       bulkBusy=true;spin(submit,"Preparing ZIP…");cancel.disabled=true;
       try{
         const ready=await api("/outputs/bulk/prepare","POST",{layout});
         const a=put("a","Download");a.href="/api/v1/studio/outputs/bulk/zip/"+encodeURIComponent(ready.token);
         a.download="all-clips-"+layout+".zip";document.body.append(a);a.click();a.remove();
         $("output-job-status").textContent="ZIP ready. Download continues in your browser.";dialog.close();
       }catch(err){note.textContent=err.message;}
       finally{bulkBusy=false;unspin(submit);cancel.disabled=false;}
       return;
     }
     bulkBusy=true;spin(submit,"Deleting…");cancel.disabled=true;
     try{
       const result=await api("/outputs/bulk/delete","POST",{confirmation:"delete_all",snapshot:bulkSnapshot.snapshot});
       for(const id of result.deleted_ids)deleted.add(id);
       if(selected&&deleted.has(selected))collapseOutputJob();
       renderOutputJobs([...latestJobs.values()].filter(j=>j.state==="completed"&&!deleted.has(j.id)));
       $("output-job-status").textContent=result.deleted_ids.length+" completed jobs removed. VPS storage cleanup queued."+(result.held_jobs?" "+result.held_jobs+" awaiting acknowledgement retained.":"");
       dialog.close();await refresh();
     }catch(err){note.textContent=err.message+" Close and reopen to check the latest outputs.";}
     finally{bulkBusy=false;unspin(submit);cancel.disabled=false;}
   });
 }
 function renderOutputJobs(jobs){
   const root=$("output-jobs"),ids=new Set(jobs.map(j=>j.id));
   $("output-download-all").disabled=false;
   $("output-delete-all").disabled=false;
   if(selected&&!ids.has(selected))collapseOutputJob();
   for(const [id,row] of outputJobRows)if(!ids.has(id)){row.card.remove();outputJobRows.delete(id);}
   const empty=$("output-jobs-empty");
   if(!jobs.length){if(!empty){const p=put("p","No completed jobs yet.");p.id="output-jobs-empty";p.className="studio-note";root.append(p);}return;}
   empty?.remove();
   for(const [index,job] of jobs.entries()){
     let row=outputJobRows.get(job.id);
     if(!row){
       const card=put("div",""),header=put("div",""),body=put("div",""),actions=put("div","");
       card.className="studio-job-card";card.dataset.jobId=job.id;header.className="studio-job-header";body.className="studio-job-body";body.hidden=true;body.id="output-detail-"+job.id;
       const toggle=button("",()=>{if(selected===job.id)collapseOutputJob();else showOutputs(job.id);});
       toggle.className="studio-job-toggle";toggle.setAttribute("aria-expanded","false");toggle.setAttribute("aria-controls",body.id);
       const json=put("a","Download JSON");json.className="studio-secondary studio-job-download";json.href="/api/v1/studio/requests/"+job.id+"/gpu-scan-json";json.title="Original GPU scan result (source timestamps)";
       json.addEventListener("click",event=>{event.preventDefault();if(json.getAttribute("aria-disabled")==="true")return;void downloadFile(json.href,"gpu-scan-"+job.id.slice(0,8)+".json",json,$("output-job-status"));});
       const zip=button("Download ZIP",()=>downloadZip(job.id,true,zip));
       const remove=button("Delete",()=>deleteJob(job,remove,$("output-job-status")));remove.className="studio-danger";
       const rename=button("Rename",()=>openBatchRename(job));
       actions.className="studio-actions studio-job-actions";actions.append(rename,json,zip,remove);header.append(toggle,actions);card.append(header,body);
       row={card,body,toggle,json,zip,remove};outputJobRows.set(job.id,row);
     }
     const label=(job.identity_name?job.identity_name+" · ":"Job ")+displayJobId(job)+" · "+(job.clip_count??0)+" clips"+(Number.isFinite(job.clip_duration_ms)?" · "+(job.clip_duration_ms/1000).toFixed(2)+" s":"");
     if(row.toggle.textContent!==label)row.toggle.textContent=label;
     row.toggle.title="Request ID: "+job.id;
     if(job.gpu_scan_available){row.json.href="/api/v1/studio/requests/"+job.id+"/gpu-scan-json";row.json.removeAttribute("aria-disabled");row.json.title="Original GPU scan result (source timestamps)";}else{row.json.removeAttribute("href");row.json.setAttribute("aria-disabled","true");row.json.title="No retained GPU scan for this job";}
     row.remove.disabled=deleting.has(job.id)||Boolean(job.gpu_command)||Boolean(job.gpu_phase&&!["acknowledged","failed_clean","cancelled_clean","vps_failed","vps_cancelled"].includes(job.gpu_phase));
     // Append only when order changes; never detach an expanded playing video during polling.
     const at=root.children[index];
     if(at!==row.card)root.insertBefore(row.card,at||null);
   }
 }
 async function deleteJob(job,remove,note){
   if(deleting.has(job.id)||deleted.has(job.id))return;
   deleting.add(job.id);spin(remove,"Deleting…");
   try{
     await api("/requests/"+job.id,"DELETE");
     deleted.add(job.id);
     $("request-rows").querySelectorAll("[data-request-id]").forEach(row=>{if(row.dataset.requestId===job.id)row.remove();});
     if(kind==="extractor"){
       if(selected===job.id)collapseOutputJob();
       outputJobRows.get(job.id)?.card.remove();outputJobRows.delete(job.id);
     }else{
       for(const option of [...$("result-request").options])if(option.value===job.id)option.remove();
       if(selected===job.id){selected=null;++seq;$("person-results").replaceChildren();$("output-list").replaceChildren();const video=$("output-preview");video.pause();video.removeAttribute("src");video.load();video.hidden=true;}
     }
     note.textContent="Request deleted.";await refresh();
   }catch(err){note.textContent=err.message;}
   finally{unspin(remove);deleting.delete(job.id);if(!deleted.has(job.id))await refresh();}
 }
 function orderedQueueJobs(jobs){
   if(kind!=="extractor")return jobs;
   const rank=job=>["completed","failed","cancelled","batch_expanded"].includes(job.state)?2:
     (["processing","delivering","staging"].includes(job.state)||(job.state==="ready"&&job.message.startsWith("GPU uploading:")&&job.progress!==100))?0:1;
   // Match the scheduler's FIFO tie-breaker without mutating the API response.
   return [...jobs].sort((a,b)=>rank(a)-rank(b)||(a.created_at??0)-(b.created_at??0)||a.id.localeCompare(b.id));
 }
 const QUEUE_PAGE_SIZE=10;
 let queuePage=1;
 function queuePageWindow(jobs,page){
   const pages=Math.max(1,Math.ceil(jobs.length/QUEUE_PAGE_SIZE));
   page=Math.max(1,Math.min(page,pages));
   const start=(page-1)*QUEUE_PAGE_SIZE;
   return {page,pages,start,items:jobs.slice(start,start+QUEUE_PAGE_SIZE)};
 }
 function renderQueueRows(jobs){
   const rows=$("request-rows");
   rows.replaceChildren();
   const ordered=orderedQueueJobs(jobs).filter(item=>!deleted.has(item.id)&&(kind!=="extractor"||item.state!=="completed"));
   let visible=ordered;
   if(kind==="extractor"){
     const page=queuePageWindow(ordered,queuePage);queuePage=page.page;visible=page.items;
     $("queue-pagination").hidden=page.pages<=1;
     $("queue-page-prev").disabled=queuePage===1;
     $("queue-page-next").disabled=queuePage===page.pages;
     $("queue-page-status").textContent="Showing "+(ordered.length?page.start+1:0)+"–"+(page.start+visible.length)+" of "+ordered.length+" jobs · Page "+queuePage+" of "+page.pages;
   }
   if(!ordered.length){if(kind==="extractor"){const empty=put("p","No requests yet.");empty.className="studio-note studio-queue-empty";rows.append(empty);}else{const tr=document.createElement("tr"),td=put("td","No requests yet.");td.colSpan=5;tr.append(td);rows.append(tr);}}
   for(const job of visible){const tr=document.createElement(kind==="extractor"?"article":"tr");tr.dataset.requestId=job.id;
       const gpuUploading=job.state==="ready"&&job.message.startsWith("GPU uploading:");
       const label=gpuUploading?(job.progress===100?"GPU input ready":"Uploading to GPU"):job.state.replaceAll("_"," ");
       if(kind==="extractor"){
         tr.className="studio-queue-job";
         const info=document.createElement("div");info.className="studio-queue-job-info";
         const title=put("strong",(job.identity_name?job.identity_name+" · ":"Job ")+displayJobId(job));
         title.title="Request ID: "+job.id;
         const waiting=job.state==="ready"&&!gpuUploading;
         const detail=put("p",waiting?"Queued · Input ready":label.charAt(0).toUpperCase()+label.slice(1)+(job.state!=="completed"&&job.progress!==null?" · "+job.progress+"%":""));
         detail.className="studio-note";info.append(title,detail);
         if(job.state!=="completed"&&job.message){
           const text=queueJobMessage(job),message=put("p",text);message.className="studio-note";info.append(message);
           if(job.state==="failed"&&text!==job.message){
             const details=put("details",""),summary=put("summary","Job details"),technical=put("pre",job.message);
             details.className="studio-job-diagnostics";details.append(summary,technical);info.append(details);
           }
         }
         tr.append(info);
       }else{[job.id.slice(0,8),gpuUploading?(job.progress===100?"GPU input ready":"Uploading to GPU"):job.state.replaceAll("_"," "),job.progress===null?"—":job.progress+"%",job.message].forEach(t=>tr.append(put("td",t)));}
       const actions=document.createElement(kind==="extractor"?"div":"td");if(kind==="extractor"){actions.className="studio-actions studio-queue-job-actions";actions.append(button("Rename",()=>openBatchRename(job)));}if(kind!=="extractor"||job.state==="completed")actions.append(button("Outputs",()=>showOutputs(job.id)));
       if(job.state==="batch_expanded")actions.append(button("Batch videos",()=>showBatch(job.id)));
       if(job.state==="review")actions.append(button("Review ranges",()=>showReview(job.id)));
       if(job.state==="failed"&&(job.message.startsWith("Drive intake:")||job.message.startsWith("YouTube intake:")))actions.append(button("Retry intake",async()=>{try{await api("/requests/"+job.id+"/intake","POST");status.textContent="Input intake requested";await refresh();}catch(err){status.textContent=err.message;}}));
       if(job.gpu_command)actions.append(put("span",job.gpu_command==="cancel"?(job.state==="cancelled"?"GPU cleanup pending":"Cancellation pending"):"Retry pending"));
       else{
         const gpuAction=(name,action)=>button(name,async()=>{try{await api("/requests/"+job.id+"/gpu/"+action,"POST");status.textContent="GPU "+action+" requested";await refresh();}catch(err){status.textContent=err.message;}});
         if(job.gpu_cancel_allowed===true)actions.append(gpuAction(job.gpu_phase?.startsWith("vps_")?"Cancel VPS":"Cancel job","cancel"));
         if(job.state==="failed"&&["failed","failed_clean","vps_failed"].includes(job.gpu_phase))actions.append(gpuAction(job.gpu_phase==="vps_failed"?"Retry VPS":"Retry GPU","retry"));
       }
       if(!job.gpu_command&&!gpuUploading&&(!job.gpu_phase||["acknowledged","failed_clean","cancelled_clean","vps_failed","vps_cancelled"].includes(job.gpu_phase))&&["awaiting_input","ready","failed","cancelled","completed"].includes(job.state)){
         const remove=button(deleting.has(job.id)?"Deleting…":"Delete",()=>deleteJob(job,remove,status));if(deleting.has(job.id))remove.setAttribute("aria-busy","true");
         remove.disabled=deleting.has(job.id);if(kind==="extractor")remove.className="studio-danger";actions.append(remove);
       }
       if(job.state==="awaiting_input")actions.append(button("Cancel",async()=>{try{await api("/requests/"+job.id+"/cancel","POST");await refresh();if(selected===job.id)await showOutputs(job.id);}catch(err){status.textContent=err.message;}}));
       tr.append(actions);rows.append(tr);}
 }
 if(kind==="extractor"){
   $("queue-page-prev").onclick=()=>{queuePage--;renderQueueRows([...latestJobs.values()]);};
   $("queue-page-next").onclick=()=>{queuePage++;renderQueueRows([...latestJobs.values()]);};
 }
 async function refresh(){
   if(refreshing||document.hidden)return;refreshing=true;
   try{const data=await api("/requests?kind="+kind);
     if(kind==="extractor")await refreshQueueWorker(data.paused,data.requests);
     else queueState(data.paused,data.requests);
     jobLabels.clear();latestJobs.clear();for(const job of data.requests){jobLabels.set(job.id,displayJobId(job));latestJobs.set(job.id,job);}
     const complete=data.requests.filter(j=>j.state==="completed"&&!deleted.has(j.id));
     if(kind==="extractor")renderOutputJobs(complete);
     else{
       const picker=$("result-request"),prior=picker.value;
       picker.replaceChildren(new Option("Select a request",""));for(const job of complete)picker.add(new Option(job.id.slice(0,8),job.id));if([...picker.options].some(o=>o.value===prior))picker.value=prior;
     }
     renderQueueRows(data.requests);
   }catch(err){status.textContent="Refresh failed: "+err.message;}finally{refreshing=false;}
 }
 let queueBusy=false, queueConfig=null, queueGroup=null, queueJobs=[];
 const gpuAPI=(path,method="GET")=>api(path,method,undefined,"/api/v1/gpu");
 function queueWorkerPresentation(){
   const scheduler=queueConfig?.scheduler,raw=scheduler?.status||"",display=scheduler?.display_status||"";
   const kind=raw.split(":",1)[0];
   if(!queueConfig||scheduler?.online===false)return {label:"Worker status unavailable",tone:"warning",blocked:true};
   if(kind==="worker_reconcile_required"&&/Worker HTTP (400|401|403|404|409|413|422|429|507)\b/.test(raw))return {label:"Worker needs attention",tone:"warning",blocked:true};
   if(kind==="scheduler_error_reconcile"||/^Worker unavailable/.test(display))return {label:"Worker needs attention",tone:"warning",blocked:true};
   // Display labels are presentation only; raw protocol errors belong in details.
   if(/^(?:Deploying|Starting Worker|Stopping|Worker Ready|Queue Paused|Finishing active jobs|Auto Stop Countdown|Running|Stopped|Manual mode|Checking Worker|Reconnecting|Cooldown|Reallocating|Waiting for)/.test(display)&&!/(?:HTTP\s*\d|\/api\/|reconcile|[a-f0-9]{32})/i.test(display))return {label:display,tone:/^(?:Worker Ready|Running)/.test(display)?"success":"neutral",blocked:!queueConfig.dispatch_enabled};
   return {label:"Worker needs attention",tone:"warning",blocked:true};
 }
 function queueJobStatus(message){
    if(message==="Waiting for GPU: queue_paused"||queueConfig?.scheduler?.paused)return "Queue Paused";
    const worker=queueWorkerPresentation();
    return worker.tone==="warning"?"Waiting for worker":worker.label;
  }
  function queueJobMessage(job){
    const message=job.message||"";
    if(job.state==="ready"&&!message.startsWith("GPU uploading:"))return job.message.startsWith("Waiting for GPU:")?queueJobStatus(job.message):(queueConfig?.scheduler?.paused?"Queue Paused":"Waiting for worker");
    if(/(?:Worker HTTP|\/api\/jobs\/|reconcile recorded attempt|worker_reconcile_required|instance_uncertain)/i.test(message))return job.state==="failed"?"Processing could not finish. Open job details.":"Waiting for worker";
    return message;
  }
  function queueState(paused,jobs=queueJobs){
   queueJobs=jobs;
   $("queue-pause").disabled=queueBusy||paused;
   $("queue-resume").disabled=queueBusy||!paused||queueConfig?.scheduler?.action==="stop";
   if(kind!=="extractor"){$("queue-status").textContent=paused?"Paused":"Active";return;}
   const count=fn=>jobs.filter(j=>!deleted.has(j.id)&&fn(j)).length;
   const scan=count(j=>j.state==="processing"&&!j.gpu_phase?.startsWith("vps_"));
   const uploading=count(j=>j.state==="ready"&&j.message.startsWith("GPU uploading:")&&j.progress!==100);
   const gpuReady=count(j=>j.state==="ready"&&j.message.startsWith("GPU uploading:")&&j.progress===100);
   const delivering=count(j=>j.state==="delivering");
   const intake=count(j=>["awaiting_input","staging"].includes(j.state));
   const vpsReady=count(j=>j.state==="ready"&&!j.message.startsWith("GPU uploading:")&&!j.gpu_phase?.startsWith("vps_processing"));
   const exporting=count(j=>j.state==="processing"&&j.gpu_phase?.startsWith("vps_"));
   const worker=queueWorkerPresentation();
   const active=scan+uploading+delivering+exporting;
   const state=paused?"Paused":worker.tone==="warning"?"Needs attention":active?"Running":vpsReady+gpuReady+intake?"Waiting":"Idle";
   $("queue-status").textContent=state;
   $("queue-status").dataset.tone=paused?"neutral":worker.tone==="warning"?"warning":active?"success":"neutral";
   const metrics=$("queue-metrics");
   if(metrics){
     metrics.replaceChildren();
     for(const [name,value] of [["GPU processing",scan+" / "+(queueConfig?.parallel??"—")],["Uploading",uploading],["GPU ready",gpuReady],["Delivering",delivering],["Intake",intake],["Queued",vpsReady],["VPS export",exporting]]){
       const metric=put("span",name+" "),count=put("strong",String(value));metric.append(count);metrics.append(metric);
     }
   }
 }
 async function refreshQueueWorker(paused,jobs){
   const results=await Promise.allSettled([gpuAPI("/config"),gpuAPI("/status/cached")]);
   queueConfig=results[0].status==="fulfilled"?results[0].value:null;
   const worker=results[1].status==="fulfilled"?results[1].value:null;
   queueGroup=worker?.status??null;
   const presentation=queueWorkerPresentation();
   $("queue-worker-status").textContent=presentation.label;
   $("queue-worker-status").dataset.tone=presentation.tone;
   const diagnostics=$("queue-diagnostics"),technical=$("queue-technical-status");
   if(diagnostics&&technical){
     const raw=queueConfig?.scheduler?.status||"";
     const useful=Boolean(raw)&&(presentation.tone==="warning"||/reconcile|unavailable|uncertain|timed_out/.test(raw));
     diagnostics.hidden=!useful;
     technical.textContent=useful?raw:"";
   }
    queueState(queueConfig?.scheduler?.paused??paused,jobs);
 }
 async function queueCommand(action){
   if(queueBusy)return;const trigger=$("queue-"+action);
   if(trigger.disabled)return;
   const wasPaused=$("queue-resume").disabled===false;
   queueBusy=true;spin(trigger,action==="pause"?"Pausing…":"Resuming…");$("queue-pause").disabled=$("queue-resume").disabled=true;
   let paused=wasPaused;
   try{const data=await api("/queue/"+action,"POST");paused=data.paused;status.textContent=data.paused?"Queue paused; active work may finish.":"Queue resumed";}
   catch(err){status.textContent=err.message;}
   finally{queueBusy=false;unspin(trigger);queueState(paused);await refresh();}
 }
 $("queue-pause").onclick=()=>queueCommand("pause");$("queue-resume").onclick=()=>queueCommand("resume");
 setView("new");
 if(kind==="extractor"){referenceBusy(true);for(const k of ["cut_mode","include_audio","auto_approve_export"])form.elements[k].disabled=true;api("/extractor-defaults").then(cfg=>{
   for(const k of ["output_folder","mode","threshold","scan_quality","cut_mode"])form.elements[k].value=cfg[k]??"";
   form.elements.include_audio.value=String(cfg.include_audio??true);
   form.elements.auto_approve_export.value=String(cfg.auto_approve_export??true);
   syncSource();form.elements.mode.onchange();return loadLibrary();
 }).then(()=>{defaultsReady=true;for(const k of ["cut_mode","include_audio","auto_approve_export"])form.elements[k].disabled=false;referenceBusy(false);
 }).catch(err=>{status.textContent="Cannot load extractor settings or saved references: "+err.message+". Reload to retry.";});}
 refresh();const timer=setInterval(refresh,10000);window.addEventListener("pagehide",()=>clearInterval(timer),{once:true});
})();

