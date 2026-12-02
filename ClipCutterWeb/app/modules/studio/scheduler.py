"""Dedicated scheduler source; never auto-launch from ASGI or tests.

Enable only after finalization, operator approval and real runtime acceptance.
One root-configured owner, one approved group, one worker. No implicit deployment.
"""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
import time
from .store import Store,safe_dir
from .gpu import GPUStore,group_path,clipcutter_group_name
from .dispatch import Dispatcher,WorkerClient,DispatchError
from .lifecycle import Lifecycle,SaladAPI,LifecycleError
from .eligibility import blocker
from .vps_export import local_row
from .review import auto_review_pending,approve_automatically
from .completed_cleanup import pending as pending_cleanup,cleanup as cleanup_completed
from .bulk_outputs import pending_delete,purge_deleted

def authorized(store,cfg=None):
    return (os.environ.get("CLIPCUTTER_SCHEDULER_ENABLED")=="1" and
        os.environ.get("CLIPCUTTER_LIFECYCLE_ENABLED")=="1" and
        os.environ.get("CLIPCUTTER_APPROVED_OWNER","").casefold()==store.owner and
        bool(store.owner) and (cfg is None or (group_path(cfg)==os.environ.get("CLIPCUTTER_APPROVED_SALAD_GROUP") and
        clipcutter_group_name(cfg.salad_container_group) and cfg.parallel in (1,2) and
        cfg.worker_gateway==os.environ.get("CLIPCUTTER_APPROVED_WORKER_GATEWAY"))))

POLICY_FIELDS={"auto_start","image_pull_threshold","image_pull_seconds",
               "salad_max_reallocations","salad_reallocate_cooldown","parallel"}
PRELOAD_JOBS=2
PRELOAD_RECHECK_SECONDS=10

def policy_only_change(old,new):
    return old.model_dump(exclude=POLICY_FIELDS)==new.model_dump(exclude=POLICY_FIELDS)

class Control:
    def __init__(self,store):
        self.store=store
        with store.connect() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS scheduler_control (
              id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL, action TEXT,
              status TEXT NOT NULL, heartbeat REAL NOT NULL)""")
            c.execute("INSERT OR IGNORE INTO scheduler_control VALUES (1,0,NULL,'offline',0)")
            c.execute("CREATE TABLE IF NOT EXISTS scheduler_status_age (id INTEGER PRIMARY KEY CHECK(id=1), kind TEXT NOT NULL, since REAL NOT NULL)")
    def snapshot(self):
        with self.store.connect() as c:
            row=dict(c.execute("SELECT paused,action,status,heartbeat FROM scheduler_control WHERE id=1").fetchone())
            age=c.execute("SELECT kind,since FROM scheduler_status_age WHERE id=1").fetchone()
            row["status_since"]=age["since"] if age and age["kind"]==row["status"].split(":",1)[0] else row["heartbeat"]
        row["paused"]=bool(row["paused"])
        row["online"]=0<=time.time()-row["heartbeat"]<90
        return row
    def set_paused(self,paused):
        """Owner queue control, independent of paid GPU authorization."""
        with self.store.admission(),self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE scheduler_control SET paused=?,action=NULL WHERE id=1",(int(paused),))
        return self.snapshot()
    def command(self,action,cfg):
        if action in ("pause","resume"):return self.set_paused(action=="pause")
        if not authorized(self.store,cfg):raise LifecycleError("Scheduler activation gate closed")
        with self.store.admission():
            # Re-read under the same admission lock used by config and dispatch.
            latest,key,token=GPUStore(self.store).snapshot()
            if latest!=cfg or not authorized(self.store,latest):raise LifecycleError("Configuration changed; retry")
            row=self.snapshot()
            if not row["online"]:raise LifecycleError("Scheduler offline")
            with self.store.connect() as c:
                c.execute("UPDATE scheduler_control SET action=NULL WHERE id=1")
                if action=="retry":
                    c.execute("UPDATE scheduler_control SET status='recheck_requested' WHERE id=1")
            if action=="retry":return self.snapshot()
            if action not in ("start","stop"):raise LifecycleError("Unknown scheduler command")
            if cfg.auto_start:raise LifecycleError("Select Manual mode first")
            if not key or not token:raise LifecycleError("Configure Salad and worker credentials first")
            api=SaladAPI(cfg,key)
            try:
                try:worker=WorkerClient(cfg.worker_gateway,token,key,None)
                except DispatchError as exc:raise LifecycleError("Worker configuration is not authorized") from exc
                try:
                    life=Lifecycle(self.store,cfg,api,worker)
                    state=life.tick(paused=row["paused"],manual=action,force=True)
                    record=life.snapshot()
                finally:worker.close()
            finally:api.close()
            # Do not impersonate the scheduler heartbeat. Only publish the
            # immediate outcome, leaving provider confirmation to observation.
            with self.store.connect() as c:
                now=time.time()
                c.execute("UPDATE scheduler_control SET status=?,action=NULL WHERE id=1",(state,))
                c.execute("""INSERT INTO scheduler_status_age VALUES(1,?,?) ON CONFLICT(id)
                    DO UPDATE SET kind=excluded.kind,since=excluded.since WHERE scheduler_status_age.kind!=excluded.kind""",
                    (state,now))
            if record.get("mutation_error",{}).get("action")==action:
                raise LifecycleError("Salad request could not be confirmed; refresh worker status")
            allowed={"start":{"start_pending_confirmation","ready","ready_dispatch_blocked","worker_busy",
                               "waiting_for_instance","health_check_passed","checking_download","downloading_healthy",
                               "slow_download_no_reallocation","waiting_for_allocating"},
                     "stop":{"stop_pending_confirmation","stopped"}}
            if state not in allowed[action]:
                raise LifecycleError("Worker action not performed: "+state.replace("_"," "))
            return self.snapshot()

    def mark(self,status,clear=None):
        with self.store.connect() as c:
            now=time.time()
            c.execute("UPDATE scheduler_control SET status=?,heartbeat=? WHERE id=1",(status,now))
            c.execute("""INSERT INTO scheduler_status_age VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,since=excluded.since WHERE scheduler_status_age.kind!=excluded.kind""",(status.split(":",1)[0],now))
            if clear:c.execute("UPDATE scheduler_control SET action=NULL WHERE id=1 AND action=?",(clear,))

class Scheduler:
    def __init__(self,store,api,worker,cfg):
        self.store=store;self.cfg=cfg;self.api=api;self.worker=worker
        self.dispatch=Dispatcher(store,worker);self.lifecycle=Lifecycle(store,cfg,api,worker)
        self.control=Control(store)
        self.pool=ThreadPoolExecutor(max_workers=6,thread_name_prefix="studio-lane")
        self.flights={};self.cursor=0;self.closing=False
        self.preloaded={};self.preload_instance=None
        self.last_error=None;self.last_error_until=0
        self.live_config=None
    def close(self):
        self.closing=True
        self.pool.shutdown(wait=True)
        self.dispatch.close()  # VPS intake is owned by the independent web-process queue.
    def _jobs(self):
        with self.store.connect() as c:
            return [dict(x) for x in c.execute("""SELECT r.id,r.state,r.payload,r.message,a.phase,g.action AS command FROM requests r
             LEFT JOIN gpu_attempts a ON a.job_id=r.id LEFT JOIN gpu_commands g ON g.job_id=r.id WHERE r.owner=? ORDER BY r.created_at,r.id""",(self.store.owner,))]
    @staticmethod
    def eligible(row):
        import json
        return blocker(json.loads(row["payload"])) is None
    def _may_start(self,limit):
        ctl=self.control.snapshot()
        rec=self.lifecycle.snapshot()
        return (not self.closing and not ctl["paused"] and ctl["action"] is None
                and self.cfg.parallel==limit and rec.get("status") in ("ready","worker_busy")
                and type(rec.get("concurrency")) is int and rec["concurrency"]>=limit)

    def _launch(self,lane,jid,*,limit,admit=False,observe=False):
        if lane in self.flights or jid in {job for job,_ in self.flights.values()}:return False
        options=dict(allow_start=admit,allow_during_intake=admit,render_limit=limit,observe_only=observe)
        if admit:options["may_start"]=lambda:self._may_start(limit)
        future=self.pool.submit(self.dispatch.tick,jid,**options)
        self.flights[lane]=(jid,future)
        return True

    def _reap(self):
        for lane,(jid,future) in list(self.flights.items()):
            if not future.done():continue
            del self.flights[lane]
            try:
                result=future.result()
                if lane=="upload":
                    if result=="preloaded":self.preloaded[jid]=time.monotonic()
                    else:self.preloaded.pop(jid,None)
            except DispatchError as exc:
                self.preloaded.pop(jid,None)
                self.last_error="worker_reconcile_required: "+str(exc)[:250]
                self.last_error_until=time.monotonic()+10
            except Exception:
                self.preloaded.pop(jid,None)
                self.last_error="scheduler_error_reconcile"
                self.last_error_until=time.monotonic()+10

    def tick(self):
        self._reap()
        self.store.finalize_queued_cancellations()
        with self.store.admission():
            if self.live_config is not None:
                gpu,key,token=self.live_config
                updated,new_key,new_token=gpu.snapshot()
                if (new_key,new_token)!=(key,token) or not policy_only_change(self.cfg,updated) or not authorized(self.store,updated):
                    self.control.mark("configuration_changed_restart_required")
                    return "configuration_changed_restart_required"
                if updated!=self.cfg:
                    self.cfg=updated;self.lifecycle.cfg=updated;self.lifecycle.idle_since=None
            controls=self.control.snapshot();paused=controls["paused"]
            # Discard pre-upgrade queued commands, never execute them later.
            if controls["action"] is not None:
                with self.store.connect() as c:c.execute("UPDATE scheduler_control SET action=NULL WHERE id=1")
            state=self.lifecycle.tick(paused=paused,force=controls["status"]=="recheck_requested")
            record=self.lifecycle.snapshot()
            capacity=record.get("concurrency",1)
            pipeline=record.get("pipeline_version")==1
            limit=self.cfg.parallel
            supported=type(capacity) is int and capacity>=limit and (limit==1 or pipeline)
            # Do not contact a deploying/stopped worker just because a local
            # attempt journal exists. Wait for authenticated lifecycle readiness.
            remote_ready=state in ("ready","worker_busy","ready_dispatch_blocked","draining","idle_countdown")
            # This cache is only a short-lived scheduling hint. The dispatcher
            # authenticates offsets and capacity again before every upload/start.
            instance=record.get("instance")
            if not remote_ready or instance!=self.preload_instance:self.preloaded.clear()
            self.preload_instance=instance
            admit=not paused and state in ("ready","worker_busy") and supported
            rows=self._jobs()
            local=[x for x in rows if local_row(x)]
            rows=[x for x in rows if not local_row(x)]
            active_phases={"create_intent","staging","start_intent","processing","output_ready","delivering","published","scan_receipt","review"}
            output_phases={"output_ready","delivering","published","scan_receipt","review"}
            upload_phases={"create_intent","staging"}
            observe_phases={"start_intent","processing"}
            active=[x for x in rows if x["phase"] in active_phases]
            staged_ids={x["id"] for x in active if x["phase"]=="staging" and not x["command"]}
            self.preloaded={jid:seen for jid,seen in self.preloaded.items()
                            if jid in staged_ids and time.monotonic()-seen<PRELOAD_RECHECK_SECONDS}
            counts=record.get("worker_counts",{})
            # Unknown remote work must not be treated as free capacity.
            known={"active_renders":sum(x["phase"] in {"start_intent","processing","staging"} for x in active),
                   "staging":sum(x["phase"] in upload_phases|{"start_intent"} for x in active),
                   "undelivered":sum(x["phase"] in observe_phases|output_phases for x in active)}
            matched=all(type(counts.get(k)) is int and 0<=counts[k]<=known[k] for k in known)
            occupied={jid for jid,_ in self.flights.values()}
            available=lambda x:x["id"] not in occupied
            def launch(lane,row,**kw):
                if row and self._launch(lane,row["id"],limit=limit,**kw):
                    occupied.add(row["id"])
            # Independent CPU lane; never occupies GPU render slots.
            cpu=next((x for x in local if available(x) and
                (x["command"] or x["phase"] in ("vps_processing","vps_delivering") or
                 (not paused and x["state"]=="ready" and self.eligible(x)))),None)
            if cpu and "vps" not in self.flights:
                self.flights["vps"]=(cpu["id"],self.pool.submit(self.dispatch.tick,cpu["id"],
                    allow_start=not paused,allow_during_intake=True))
                occupied.add(cpu["id"])
            # One download lane, one polling/control lane, one upload/start lane.
            # A legacy worker remains serial; existing jobs still reconcile while paused.
            if remote_ready and (pipeline or not any(lane!="cleanup" for lane in self.flights)):
                delivery=next((x for x in active if x["phase"] in output_phases and available(x)),None)
                launch("delivery",delivery)
            if remote_ready and (pipeline or not any(lane!="cleanup" for lane in self.flights)):
                observe=[x for x in rows if available(x) and (x["command"] or x["phase"] in observe_phases|{"failed","cancelled"})]
                if observe:
                    commands=[x for x in observe if x["command"]]
                    candidates=commands or observe
                    item=candidates[self.cursor%len(candidates)]
                    self.cursor+=1
                    launch("observe",item,observe=True)
            if remote_ready and (pipeline or not any(lane!="cleanup" for lane in self.flights)):
                staged=[x for x in active if x["phase"] in upload_phases and not x["command"]]
                renders=counts.get("active_renders")
                slot_free=type(renders) is int and 0<=renders<limit
                # Start the oldest staged job when a slot opens. When render
                # slots are full, skip verified preloads so the second can upload.
                uploading=next((x for x in staged if slot_free or x["id"] not in self.preloaded),None)
                if uploading:
                    if available(uploading):launch("upload",uploading,admit=admit and matched)
                elif admit and matched and (pipeline or not active):
                    # Two staging/preload slots, independent of one/two renders.
                    # Keep transfers serial and retain the output backlog bound.
                    outstanding=sum(x["phase"] in observe_phases|upload_phases for x in active)
                    staging=sum(x["phase"] in upload_phases for x in active)
                    backlog=sum(x["phase"] in output_phases for x in active)
                    preload_limit=PRELOAD_JOBS if pipeline else 0
                    if outstanding<limit+preload_limit and staging<PRELOAD_JOBS and backlog<2:
                        candidate=next((x for x in rows if available(x) and not x["command"] and x["state"]=="ready"
                                        and x["phase"] in (None,"new") and self.eligible(x)),None)
                        launch("upload",candidate,admit=True)
            # Local review approval is independent of GPU readiness and CPU encoding.
            if "approval" not in self.flights:
                candidate=next((x for x in rows if available(x) and auto_review_pending(x)),None)
                if candidate:
                    jid=candidate["id"]
                    self.flights["approval"]=(jid,self.pool.submit(approve_automatically,self.store,jid))
                    occupied.add(jid)
            # Acknowledged clip cleanup is local, including after a restart.
            if "cleanup" not in self.flights:
                jid=pending_delete(self.store)
                task=purge_deleted if jid else cleanup_completed
                if not jid:jid=pending_cleanup(self.store)
                if jid and jid not in occupied:
                    self.flights["cleanup"]=(jid,self.pool.submit(task,self.store,jid))
                    occupied.add(jid)
            status=("worker_capacity_mismatch" if state in ("ready","worker_busy") and not supported else
                    "worker_unknown_remote_work" if admit and not matched else state)
            if remote_ready and self.last_error and time.monotonic()<self.last_error_until:status=self.last_error
            elif remote_ready and any(lane not in ("vps","approval","cleanup") for lane in self.flights):status="pipeline_active" if pipeline else "dispatch_active"
            self.control.mark(status)
            for row in rows:
                if row["state"]!="ready" or row["phase"] not in (None,"new") or row["id"] in occupied:continue
                import json
                reason=blocker(json.loads(row["payload"]))
                message=("Verified inputs held: "+reason if reason else
                         "Waiting for GPU: "+("queue_paused" if paused else status))
                with self.store.connect() as c:
                    c.execute("UPDATE requests SET message=?,updated_at=? WHERE id=? AND owner=? AND state='ready' AND message!=?",
                              (message,int(time.time()),row["id"],self.store.owner,message))
            return "pipeline_active" if self.flights else None

def main():
    owner=os.environ.get("CLIPCUTTER_APPROVED_OWNER","")
    if not owner or not os.environ.get("CLIPCUTTER_WEB_DATA_ROOT"):raise SystemExit("Approved owner and storage required")
    store=Store(owner);gpu=GPUStore(store);cfg,key,token=gpu.snapshot()
    if not authorized(store,cfg):raise SystemExit("Scheduler activation gate closed")
    lockdir=safe_dir(store.root/"orchestration-locks")
    with os.fdopen(os.open(lockdir/"scheduler.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SystemExit("Scheduler already running")
        api=SaladAPI(cfg,key)
        worker=WorkerClient(cfg.worker_gateway,token,key,None)
        scheduler=Scheduler(store,api,worker,cfg)
        scheduler.live_config=(gpu,key,token)
        try:
            while True:
                result=None
                try:
                    result=scheduler.tick()
                    if result=="configuration_changed_restart_required":break
                except Exception:
                    scheduler.control.mark("scheduler_error_reconcile")
                # Release admission lock and recheck pause/config between acknowledged chunks.
                time.sleep(0.2 if result=="pipeline_active" else 3)
        finally:
            with store.connect() as c:
                c.execute("UPDATE scheduler_control SET heartbeat=0 WHERE id=1")
            scheduler.close();worker.close();api.close()

if __name__=="__main__":main()
