"""ClipCutter-only lifecycle controller, adapted from Concat's journaled rules.

Shared scheduler and authenticated direct manual control. No paid operations without a
root-approved deployment, exact dedicated group and trusted immutable image reference.
"""
from datetime import datetime
import fcntl
import json
import os
import re
import time
from uuid import UUID
import httpx
from .gpu import SALAD_API, _salad_get, group_path, image_pull_percent, group_blocker, scheduled_scaling_disabled, status_view, cache_status, cached_status, clipcutter_group_name
from .store import safe_dir
from .eligibility import blocker
from .performance import record_startup

class LifecycleError(RuntimeError):pass

START_CONFIRMATION_SECONDS=300
STOPPED_OBSERVE_SECONDS=15

class MutationRejected(LifecycleError):
    def __init__(self,status_code):
        self.status_code=status_code
        super().__init__(f"Salad mutation HTTP {status_code}; reconcile before retry")

class SaladAPI:
    def __init__(self,cfg,key,*,transport=None):
        self.path=group_path(cfg)
        self.approved=os.environ.get("CLIPCUTTER_APPROVED_SALAD_GROUP","")
        self.image=True  # validate the live group against the trusted registry policy
        if (os.environ.get("CLIPCUTTER_LIFECYCLE_ENABLED")!="1" or not key or
            not self.path or self.path!=self.approved or not clipcutter_group_name(cfg.salad_container_group)):
            raise LifecycleError("Live lifecycle is not authorized")
        self.key=key
        self.client=httpx.Client(timeout=httpx.Timeout(8,connect=3),follow_redirects=False,trust_env=False,transport=transport)
    def close(self):self.client.close()
    def group(self):return _salad_get(self.client,self.path,self.key)
    def instances(self):return _salad_get(self.client,self.path+"/instances",self.key)["instances"]
    def instance(self,i):return _salad_get(self.client,self.path+"/instances/"+str(UUID(i)),self.key)
    def mutate(self,action,i=None):
        if action not in ("start","stop","reallocate"):raise LifecycleError("Invalid action")
        suffix="/instances/"+str(UUID(i))+"/reallocate" if action=="reallocate" else "/"+action
        res=self.client.post(SALAD_API+self.path+suffix,headers={"Salad-Api-Key":self.key,"Accept":"application/json","Cache-Control":"no-cache"})
        if res.status_code not in (200,202,204):raise MutationRejected(res.status_code)

def timestamp(s,now):
    d=datetime.fromisoformat(s.replace("Z","+00:00"))
    if d.tzinfo is None or not 0<d.timestamp()<=now:raise ValueError("Invalid instance timestamp")
    return d.timestamp()

def identity(i):
    version=i.get("version")
    if version is None:raise ValueError("Missing instance version")
    return "/".join((str(UUID(i["id"])),str(UUID(i["machine_id"])),str(version)))

def zero_metrics(caps):
    return all(type(caps.get(k)) is int and caps[k]==0 for k in ("active_renders","staging","undelivered"))

class Lifecycle:
    """All tick callers must use the same owner store. One cross-process lock.
    Journal is saved before every POST; ambiguous results never repeat.
    """
    def __init__(self,store,cfg,api,worker,clock=time.time):
        self.store=store;self.cfg=cfg;self.api=api;self.worker=worker;self.clock=clock
        self.idle_since=None
        self.confirmed_stopped=False
        with store.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS gpu_lifecycle (id INTEGER PRIMARY KEY CHECK(id=1), record TEXT NOT NULL)")
            c.execute("INSERT OR IGNORE INTO gpu_lifecycle VALUES(1,'{}')")
    def _record(self):
        with self.store.connect() as c:return json.loads(c.execute("SELECT record FROM gpu_lifecycle WHERE id=1").fetchone()[0])
    def _save(self,r,state):
        r["status"]=state
        with self.store.connect() as c:c.execute("UPDATE gpu_lifecycle SET record=? WHERE id=1",(json.dumps(r),))
        return state
    def snapshot(self):return self._record()
    def _work(self):
        with self.store.connect() as c:
            rows=c.execute("SELECT id,state,payload FROM requests WHERE owner=?",(self.store.owner,)).fetchall()
            from .vps_export import local_row
            table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone()
            phases={x["job_id"]:x["phase"] for x in c.execute("SELECT job_id,phase FROM gpu_attempts")} if table else {}
            intake_pending=any(x["state"] in ("awaiting_input","staging") for x in rows)
            rows=[x for x in rows if not local_row({**dict(x),"phase":phases.get(x["id"])})]
            states=[x["state"] for x in rows]
            eligible=0
            for x in rows:
                if x["state"]!="ready":continue
                if blocker(json.loads(x["payload"])) is None:eligible+=1
            # A failed/cancelled/review attempt may still contain unacknowledged data.
            # Unknown phases conservatively block mutation.
            table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone()
            unresolved=bool(table and c.execute("SELECT 1 FROM gpu_attempts WHERE phase NOT LIKE 'vps_%' AND phase NOT IN ('acknowledged','review_ready','new','cancelled_clean','failed_clean') LIMIT 1").fetchone())
            # Pre-submit upload reservations can recover on a replacement worker;
            # submitted work and undelivered results still block cold starts.
            hard_busy=bool(table and c.execute("SELECT 1 FROM gpu_attempts WHERE phase NOT LIKE 'vps_%' AND phase NOT IN ('acknowledged','review_ready','new','cancelled_clean','failed_clean','create_intent','staging') LIMIT 1").fetchone()) or any(s in ("processing","delivering") for s in states)
        return {"intake":intake_pending,"eligible":eligible,"hard_busy":hard_busy,
            "busy":unresolved or hard_busy,
            "empty":not eligible and all(s in ("completed","failed","cancelled","deleted","review","batch_expanded","ready") for s in states) and not unresolved}
    def _post(self,r,action,i=None):
        r.pop("mutation_error",None)
        self._save(r,action+"_requested")
        try:self.api.mutate(action,i)
        except (httpx.HTTPError,LifecycleError,ValueError) as exc:
            # Persist safe diagnostics without response bodies, URLs or credentials.
            r["mutation_error"]={"action":action,"kind":type(exc).__name__}
            if isinstance(exc,MutationRejected):r["mutation_error"]["http_status"]=exc.status_code
        return self._save(r,action+"_pending_confirmation")
    def tick(self,*,paused=False,manual=None,force=False):
        if manual not in (None,"start","stop"):raise LifecycleError("Invalid manual action")
        lockdir=safe_dir(self.store.root/"lifecycle-locks")
        with os.fdopen(os.open(lockdir/"lifecycle.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as lock:
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return "busy"
            return self._tick(paused,manual,force)
    def _tick(self,paused,manual,force=False):
        now=self.clock();r=self._record()
        def done(state,reset_idle=True):
            if reset_idle:self.idle_since=None
            return self._save(r,state)
        if r.get("group") not in (None,self.api.path):return done("group_changed_reconcile")
        r["group"]=self.api.path
        if manual and self.cfg.auto_start:return done("select_manual_mode")
        work=self._work()
        wake=force or manual is not None or r.get("start_intent") or r.get("stop_intent") or work["busy"] or (
            self.cfg.auto_start and not paused and work["eligible"] and not work["intake"])
        if self.confirmed_stopped and not wake:
            view=cached_status(self.store,self.api.path)
            # Periodically observe even empty or paused queues in both modes.
            observe_due=now>=r.get("last_group_poll",0)+STOPPED_OBSERVE_SECONDS
            if view.get("status")=="stopped" and not observe_due:
                reason=view.get("group_blocker")
                if reason:return done(reason)
                if paused or work["intake"]:return done("waiting_for_drive_or_reconciliation")
                return done("idle_stopped" if self.cfg.auto_start else "manual_mode")
        if not force and now<r.get("poll_after",0):return r.get("status","waiting")
        r["poll_after"]=now+3
        self.confirmed_stopped=False
        observed=time.time()
        try:
            group=self.api.group()
            r["last_group_poll"]=now
            view=status_view(group,self.api.image)
            cache_status(self.store,self.api.path,view,observed)
            reason=group_blocker(group,self.api.image)
            state=group.get("current_state",{}).get("status")
            # Only sleep after a fresh, confirmed stopped observation with no pending
            # group changes or unsafe auto-start/scaling configuration.
            self.confirmed_stopped=(state=="stopped" and not group.get("pending_change")
                                    and reason is None)
            if reason:return done(reason)
            if group.get("pending_change"):return done("group_change_pending")
            current=group.get("current_state",{})
            stamp=str(current.get("finish_time") or current.get("start_time") or current.get("update_time") or "")
            previous=r.get("observed_group_state")
            previous_stamp=r.get("observed_group_stamp")
            changed=bool(previous and (state!=previous or (stamp and previous_stamp and stamp!=previous_stamp)))
            r.update(observed_group_state=state,observed_group_stamp=stamp)
            if state=="stopped":
                # An observed live/deploying lifecycle followed by a fresh stop
                # is not the original ambiguous start; close the old journal.
                if changed and previous!="stopped" and manual!="stop" and not r.get("stop_intent"):
                    for key in ("start_intent","start_requested_at","mutation_error"):
                        r.pop(key,None)
                    r.update(instance=None,latest_update=None,download_transition=None,
                             download_since=None,attempts=0,accepted=False,progress=None)
                    r.pop("retry_after",None);r.pop("cooldown_until",None)
                # A fresh, valid stopped group with no pending change satisfies
                # a manual Stop even if an earlier Start never reached ready.
                r.update(accepted=False,progress=None,worker_counts={},pipeline_version=None,concurrency=1)
                if r.get("stop_intent") or manual=="stop":
                    for key in ("stop_intent","start_intent","start_requested_at","mutation_error"):
                        r.pop(key,None)
                    r.update(accepted=False,progress=None)
                    return done("stopped")
                if r.get("start_intent"):
                    requested=r.get("start_requested_at")
                    # Older/incomplete journals receive a full observation window.
                    if type(requested) not in (int,float) or not 0<requested<=now:
                        r["start_requested_at"]=requested=now
                    if now-requested<START_CONFIRMATION_SECONDS:
                        return done("start_pending_confirmation")
                    # Never repeat an ambiguous POST on a timer or service restart.
                    # Explicit Retry + fresh stopped/no pending change + ordinary
                    # admission gates are required before authorizing a new Start.
                    if not (force and (not paused or manual=="start") and not work["intake"] and not work["hard_busy"] and
                            (manual=="start" or (self.cfg.auto_start and work["eligible"]))):
                        return done("start_confirmation_timed_out")
                    r.pop("start_intent",None);r.pop("start_requested_at",None)
                if (paused and manual!="start") or work["intake"] or work["hard_busy"]:return done("waiting_for_drive_or_reconciliation")
                if manual!="start" and not self.cfg.auto_start:return done("manual_mode")
                if not work["eligible"] and manual!="start":return done("idle_stopped")
                self.confirmed_stopped=False
                r["start_intent"]=True;r["start_requested_at"]=now
                # Recheck ledger before mutating. Atomic cross-admission gate still required
                # before enabling live scheduler.
                latest=self._work()
                if latest["intake"] or latest["hard_busy"]:
                    r.pop("start_intent",None);r.pop("start_requested_at",None);return done("waiting_for_drive_or_reconciliation")
                return self._post(r,"start")
            if state not in ("running","deploying"):return done("waiting_for_group")
            # A fresh live lifecycle confirms the start even before worker health.
            if r.get("start_intent"):
                r["start_intent"]=False
                r.pop("mutation_error",None)
            if r.get("stop_intent") and changed and previous=="running" and stamp and previous_stamp:
                # Provider reports a new lifecycle timestamp; old Stop is superseded.
                r.pop("stop_intent",None);r.pop("mutation_error",None)
            instances=self.api.instances()
            if not isinstance(instances,list):return done("waiting_for_instance")
            cache_status(self.store,self.api.path,status_view(group,self.api.image,instances),observed)
            if len(instances)!=1:return done("waiting_for_instance")
            inst=instances[0];ident=identity(inst)
            if r.get("stop_intent"):
                if r.get("instance") and r["instance"]!=ident and state=="running":
                    r.pop("stop_intent",None);r.pop("mutation_error",None)
                else:return done("stop_pending_confirmation")
            if ident!=r.get("instance"):
                r.update(instance=ident,latest_update=None,download_transition=None,download_since=None,accepted=False,progress=None)
            stage=str(inst.get("state") or "").lower()
            # Concat treats update_time as a transition timestamp, not a health
            # sample. Ready/creating observations do not require a usable stamp;
            # reallocation always does, and a valid regressing stamp is rejected.
            try:updated=timestamp(inst.get("update_time"),now)
            except (ValueError,TypeError,AttributeError,OverflowError):updated=None
            if updated is not None:
                if r.get("latest_update") is not None and updated<r["latest_update"]:return done("stale_instance_response")
                r["latest_update"]=updated
            if stage=="creating" or inst.get("ready") is True:
                r.update(accepted=True,progress=100)
            if stage=="running" and inst.get("ready") is True:
                caps=self.worker.capabilities() # authenticated worker source identity + protocol + health
                record_startup(self.store,caps,now,r.get("start_requested_at"))
                r.pop("start_requested_at",None)
                r.pop("mutation_error",None)
                r.update(start_intent=False,attempts=0,accepted=True,progress=100,
                         pipeline_version=caps.get("pipeline_version"),concurrency=caps.get("concurrency",1),
                         worker_counts={k:caps.get(k) for k in ("active_renders","staging","undelivered")})
                r.pop("retry_after",None)
                if not zero_metrics(caps) or work["busy"]:return done("worker_busy")
                if manual=="stop" or (self.cfg.auto_start and work["empty"]):
                    if work["intake"] or work["busy"] or (manual!="stop" and not work["empty"]):return done("draining")
                    if manual!="stop":
                        if self.idle_since is None:self.idle_since=now
                        if now-self.idle_since<60:return done("idle_countdown",False)
                    latest=self._work()
                    if latest["intake"] or latest["busy"] or (manual!="stop" and not latest["empty"]):return done("draining")
                    if not zero_metrics(self.worker.capabilities()):return done("worker_busy")
                    # Match Concat: refresh group immediately before a Stop POST.
                    final_group=self.api.group()
                    final_reason=group_blocker(final_group,self.api.image)
                    if final_reason:return done(final_reason)
                    if final_group.get("pending_change") or final_group.get("current_state",{}).get("status")!="running":
                        return done("group_change_pending")
                    r["stop_intent"]=True;self.idle_since=None
                    return self._post(r,"stop")
                if paused:return done("ready_dispatch_blocked")
                return done("ready")
            if stage=="creating":return done("health_check_passed")
            if stage!="downloading":
                r.update(download_transition=None,download_since=None,accepted=False,progress=None)
                return done("waiting_for_"+str(stage) if stage in ("allocating","stopping") else "instance_uncertain")
            if updated is None:return done("download_timestamp_unavailable")
            transition=inst["update_time"]
            if transition!=r.get("download_transition"):
                r.update(download_transition=transition,download_since=updated,accepted=False)
            progress=image_pull_percent(inst.get("pulling_progress"));r["progress"]=progress
            if progress is None:return done("download_progress_unavailable")
            if progress>=self.cfg.image_pull_threshold:r["accepted"]=True
            if r["accepted"]:return done("downloading_healthy")
            if now-r["download_since"]<self.cfg.image_pull_seconds:return done("checking_download")
            if manual or not self.cfg.auto_start or paused or work["intake"] or work["hard_busy"]:return done("slow_download_no_reallocation")
            key=ident+"/"+transition
            if key in r.get("reallocated",[]):return done("waiting_for_reallocation")
            if now<r.get("cooldown_until",0):return done("reallocation_cooldown")
            budget=self.cfg.salad_max_reallocations
            if budget==0:return done("reallocation_disabled")
            if r.get("attempts",0)>=budget:
                r.setdefault("retry_after",now+300)
                if now<r["retry_after"]:return done("retry_cycle_cooldown")
                r["attempts"]=0;r.pop("retry_after",None)
            fresh=self.api.instance(inst["id"])
            if (identity(fresh)!=ident or fresh.get("update_time")!=transition or
                str(fresh.get("state") or "").lower()!="downloading" or fresh.get("ready") is not False):
                return done("instance_changed_rechecking")
            confirmed=image_pull_percent(fresh.get("pulling_progress"));r["progress"]=confirmed
            if confirmed is None:return done("download_progress_unavailable")
            if confirmed>=self.cfg.image_pull_threshold:
                r["accepted"]=True;return done("downloading_healthy")
            latest=self._work()
            if latest["intake"] or latest["hard_busy"]:return done("waiting_for_drive_or_reconciliation")
            # Keep complete journal for this group. Refuse mutation instead of dropping old entries.
            actions=r.setdefault("reallocated",[])
            if len(actions)>=4096:return done("journal_capacity_reconcile")
            actions.append(key);r["attempts"]=r.get("attempts",0)+1
            r["cooldown_until"]=now+self.cfg.salad_reallocate_cooldown
            return self._post(r,"reallocate",inst["id"])
        except (httpx.HTTPError,LifecycleError,RuntimeError,ValueError,TypeError,KeyError,AttributeError):
            self.confirmed_stopped=False
            return done("api_or_worker_unavailable")
