"""Lifecycle regressions using fake Salad and worker; no real paid operations."""
from datetime import datetime,timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from app.modules.studio.contracts import JobRequest
from app.modules.studio.store import Store
from app.modules.studio.gpu import GPUSettings
from app.modules.studio.lifecycle import Lifecycle,SaladAPI,LifecycleError,MutationRejected,START_CONFIRMATION_SECONDS

def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
IMAGE="ghcr.io/dilshadshahsyed883-cmd/clipcutter-gpu-private-test@sha256:"+"1"*64
GROUP="/organizations/voice-generation/projects/default/containers/clipcutter-gpu"
class FakeSalad:
    path=GROUP;image=IMAGE
    def __init__(self):
        self.state="stopped";self.posts=[];self.fail=False
        self.item={"id":"00000000-0000-4000-8000-000000000001","machine_id":"00000000-0000-4000-8000-000000000002",
                   "version":1,"state":"downloading","ready":False,"update_time":stamp(900),"pulling_progress":.01}
        self.fresh=None
    def group(self):
        return {"replicas":1,"autostart_policy":False,"scheduled_scaling_enabled":False,
                "container":{"image":self.image},"current_state":{"status":self.state}}
    def instances(self):return [dict(self.item)]
    def instance(self,i):return dict(self.fresh or self.item)
    def mutate(self,action,i=None):
        self.posts.append((action,i))
        if self.fail:raise LifecycleError("Ambiguous response")
class Worker:
    def __init__(self):self.metrics={"active_renders":0,"staging":0,"undelivered":0}
    def capabilities(self):return dict(self.metrics)
class Tests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.store=Store("owner",Path(tmp.name).resolve())
        self.api=FakeSalad();self.worker=Worker();self.now=1000
        self.cfg=GPUSettings(auto_start=True)
        self.life=Lifecycle(self.store,self.cfg,self.api,self.worker,lambda:self.now)
    def tick(self,step=4,**kw):
        self.now+=step;return self.life.tick(**kw)
    def job(self,key="a"*32,ready=True):
        req=JobRequest.model_validate({"request_id":key,"input":{"source":"https://drive.google.com/file/d/abcdef123456789/view"},
                                       "settings":{"kind":"analyzer"}})
        jid=self.store.create(req)["id"]
        if ready:
            self.store.transition(jid,"awaiting_input","staging","intake")
            self.store.transition(jid,"staging","ready","verified")
        return jid
    def test_rotated_trusted_image_starts_existing_ready_queue(self):
        self.job()
        with patch.object(self.api,"group",wraps=self.api.group) as group:
            old=self.api.group()
            old["container"]["image"]="ghcr.io/other/image:latest"
            group.side_effect=[old, {**old,"container":{"image":IMAGE[:-64]+"2"*64}}]
            self.assertEqual(self.tick(),"untrusted_gpu_image")
            self.assertEqual(self.api.posts,[])
            self.assertEqual(self.tick(),"start_pending_confirmation")
            self.assertEqual(self.api.posts,[("start",None)])

    def test_confirmed_stopped_polls_empty_and_intake_queues(self):
        with patch.object(self.api,"group",wraps=self.api.group) as group:
            self.assertEqual(self.tick(),"idle_stopped")
            self.assertEqual(self.tick(4),"idle_stopped")
            self.assertEqual(group.call_count,1)
            self.assertEqual(self.tick(20),"idle_stopped")
            self.assertEqual(group.call_count,2)
            jid=self.job(ready=False)
            self.assertEqual(self.tick(20),"waiting_for_drive_or_reconciliation")
            self.assertEqual(group.call_count,3)
            self.store.transition(jid,"awaiting_input","staging","intake")
            self.store.transition(jid,"staging","ready","verified")
            self.assertEqual(self.tick(),"start_pending_confirmation")
            self.assertEqual(group.call_count,4)
            self.assertEqual(self.api.posts,[("start",None)])

    def test_manual_external_start_stop_observed_with_empty_paused_queue(self):
        self.cfg.auto_start=False
        self.assertEqual(self.tick(paused=True),"waiting_for_drive_or_reconciliation")
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.assertEqual(self.tick(20,paused=True),"ready_dispatch_blocked")
        self.api.state="stopped"
        self.assertEqual(self.tick(20,paused=True),"waiting_for_drive_or_reconciliation")
        self.assertEqual(self.api.posts,[])

    def test_external_stop_after_deploying_allows_new_automatic_start(self):
        self.job()
        self.assertEqual(self.tick(),"start_pending_confirmation")
        self.api.state="deploying"
        # A healthy download isolates external-stop reconciliation from
        # the separate, intentionally unchanged slow-download policy.
        self.api.item.update(pulling_progress=.25,update_time=stamp(self.now))
        self.assertEqual(self.tick(),"downloading_healthy")
        self.assertEqual(self.api.posts,[("start",None)])
        self.api.state="stopped"
        self.assertEqual(self.tick(),"start_pending_confirmation")
        self.assertEqual(self.api.posts,[("start",None),("start",None)])

    def test_startup_history_once_per_boot(self):
        from app.modules.studio.performance import report
        self.job()
        self.now=__import__("time").time()
        self.assertEqual(self.tick(),"start_pending_confirmation")
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.worker.metrics.update(boot_id="a"*32,warmup_seconds=7.25,source_sha="b"*40)
        self.assertEqual(self.tick(20),"ready")
        self.assertEqual(self.tick(),"ready")
        self.life=Lifecycle(self.store,self.cfg,self.api,self.worker,lambda:self.now)
        self.tick()
        result=report(self.store,24)
        self.assertIn("GPU startup observations: 1",result)
        self.assertIn("Worker warmup: 7.250 s",result)
        self.assertIn("Start request to observed ready: 20.000 s",result)
        self.assertNotIn("a"*32,report(Store("other",self.store.root.parent.parent),24))

    def test_salad_hyphenated_scaling_field_allows_ready_dispatch(self):
        self.job()
        self.api.state="running"
        self.api.item.update(state="running",ready=True)
        group=self.api.group()
        group.pop("scheduled_scaling_enabled")
        group.update({"scheduled-scaling-enabled":True,"scaling-actions":[]})
        with patch.object(self.api,"group",return_value=group):
            self.assertEqual(self.tick(),"ready")
        self.assertEqual(self.api.posts,[])

    def test_scaling_unknown_enabled_or_conflicting_blocks(self):
        self.job()
        self.api.state="running"
        self.api.item.update(state="running",ready=True)
        group=self.api.group()
        group.pop("scheduled_scaling_enabled")
        for fields in ({}, {"scheduled-scaling-enabled":True},
                       {"scheduled-scaling-enabled":True,"scaling-actions":[{"cron":"0 0 * * *","replicas":0}]},
                       {"scheduled-scaling-enabled":None},
                       {"scheduled-scaling-enabled":0},
                       {"scheduled-scaling-enabled":False,"scheduled_scaling_enabled":True}):
            with self.subTest(fields=fields), patch.object(self.api,"group",return_value={**group,**fields}):
                self.assertEqual(self.tick(),"scheduled_scaling_active_or_unverified")
        self.assertEqual(self.api.posts,[])

    def test_running_worker_reused_during_later_intake(self):
        self.job()
        self.job("b"*32,ready=False)
        self.api.state="running"
        self.api.item.update(state="running",ready=True)
        self.assertEqual(self.tick(),"ready")
        self.assertEqual(self.api.posts,[])
        self.assertEqual(self.tick(paused=True),"ready_dispatch_blocked")

    def test_intake_barrier_and_start_journal(self):
        self.job(ready=True);self.job("b"*32,ready=False)
        self.assertEqual(self.tick(),"waiting_for_drive_or_reconciliation")
        self.assertEqual(self.api.posts,[])
        with self.store.connect() as c:c.execute("UPDATE requests SET state='cancelled' WHERE state='awaiting_input'")
        self.api.fail=True
        self.assertEqual(self.tick(),"start_pending_confirmation")
        self.life=Lifecycle(self.store,self.cfg,self.api,self.worker,lambda:self.now)
        self.assertEqual(self.tick(),"start_pending_confirmation")
        self.assertEqual(len(self.api.posts),1)
    def test_manual_stop_reconciles_stale_start_after_restart(self):
        self.cfg.auto_start=False
        self.job()
        self.assertEqual(self.tick(manual="start"),"start_pending_confirmation")
        self.api.state="deploying"
        self.assertEqual(self.tick(manual="start"),"slow_download_no_reallocation")
        self.api.state="stopped"
        self.life=Lifecycle(self.store,self.cfg,self.api,self.worker,lambda:self.now)
        self.assertEqual(self.tick(paused=True,manual="stop"),"stopped")
        record=self.life.snapshot()
        self.assertNotIn("start_intent",record)
        self.assertNotIn("start_requested_at",record)
        self.assertEqual(self.api.posts,[("start",None)])
        self.assertEqual(self.tick(manual="start"),"start_pending_confirmation")
        self.assertEqual(self.api.posts,[("start",None),("start",None)])

    def test_pending_change_prevents_stop_reconciliation(self):
        self.cfg.auto_start=False
        self.assertEqual(self.tick(manual="start"),"start_pending_confirmation")
        with patch.object(self.api,"group",return_value={**self.api.group(),"pending_change":True}):
            self.assertEqual(self.tick(paused=True,manual="stop"),"group_change_pending")
        self.assertTrue(self.life.snapshot()["start_intent"])
        self.assertEqual(self.tick(paused=True,manual="stop"),"stopped")

    def test_start_timeout_requires_explicit_safe_retry(self):
        self.cfg.auto_start=False
        self.job()
        self.api.fail=True
        self.assertEqual(self.tick(manual="start"),"start_pending_confirmation")
        self.assertEqual(self.life.snapshot()["mutation_error"]["kind"],"LifecycleError")
        self.assertEqual(self.tick(force=True,manual="start"),"start_pending_confirmation")
        self.life=Lifecycle(self.store,self.cfg,self.api,self.worker,lambda:self.now)
        self.assertEqual(self.tick(START_CONFIRMATION_SECONDS,manual="start"),"start_confirmation_timed_out")
        self.assertEqual(self.tick(60,manual="start"),"start_confirmation_timed_out")
        # Queue pause must block automatic starts, not a manual worker Start.
        self.assertEqual(self.tick(force=True,paused=True),"start_confirmation_timed_out")
        with patch.object(self.api,"group",return_value={**self.api.group(),"pending_change":True}):
            self.assertEqual(self.tick(force=True,manual="start"),"group_change_pending")
        self.assertEqual(self.api.posts,[("start",None)])
        jid=self.job("b"*32,ready=False)
        self.assertEqual(self.tick(force=True,manual="start"),"start_confirmation_timed_out")
        self.store.transition(jid,"awaiting_input","staging","intake")
        self.store.transition(jid,"staging","ready","verified")
        self.api.fail=False
        self.assertEqual(self.tick(force=True,manual="start"),"start_pending_confirmation")
        self.assertEqual(self.api.posts,[("start",None),("start",None)])
        self.assertNotIn("mutation_error",self.life.snapshot())
        self.assertEqual(self.tick(force=True,manual="start"),"start_pending_confirmation")
        self.assertEqual(len(self.api.posts),2)

    def test_manual_start_keeps_production_pause_independent(self):
        self.cfg.auto_start=False
        self.job()
        self.assertEqual(self.tick(paused=True,manual="start"),"start_pending_confirmation")
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.assertEqual(self.tick(paused=True,manual="start"),"ready_dispatch_blocked")
        self.assertEqual(self.api.posts,[("start",None)])

    def test_cold_start_recovers_pre_submit_upload_but_not_submitted_attempt(self):
        from app.modules.studio.dispatch import Dispatcher
        from test_gpu_dispatch import Fake
        jid=self.job()
        Dispatcher(self.store,Fake())
        with self.store.connect() as c:
            c.execute("INSERT INTO gpu_attempts VALUES (?,?,?,?,?,?,?,NULL,NULL)",
                      (jid,"a"*32,"{}","{}","create_intent","b"*40,"https://example.salad.cloud"))
            c.execute("UPDATE gpu_attempts SET phase='start_intent' WHERE job_id=?",(jid,))
        self.assertEqual(self.tick(),"waiting_for_drive_or_reconciliation")
        self.assertEqual(self.api.posts,[])
        with self.store.connect() as c:c.execute("UPDATE gpu_attempts SET phase='create_intent' WHERE job_id=?",(jid,))
        self.assertEqual(self.tick(),"start_pending_confirmation")
        self.assertEqual(self.api.posts,[("start",None)])

    def test_ready_missing_timestamp_and_creating_progress(self):
        self.job();self.api.state="deploying"
        self.api.item.update(state="creating",ready=False)
        self.api.item.pop("update_time")
        self.assertEqual(self.tick(),"health_check_passed")
        self.assertEqual(self.life.snapshot()["progress"],100)
        self.api.item.update(state="downloading",ready=False)
        self.assertEqual(self.tick(),"download_timestamp_unavailable")
        self.assertEqual(self.api.posts,[])
        self.api.state="running";self.api.item.update(state="RUNNING",ready=True)
        self.assertEqual(self.tick(),"ready")

    def test_manual_worker_external_start_observed_without_start_post(self):
        self.cfg.auto_start=False
        self.job()
        self.assertEqual(self.tick(),"manual_mode")
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.assertEqual(self.tick(20),"ready")
        self.assertEqual(self.api.posts,[])

    def test_stop_rechecks_group_before_mutating(self):
        self.cfg.auto_start=False
        self.api.state="running";self.api.item.update(state="running",ready=True)
        group=self.api.group()
        with patch.object(self.api,"group",side_effect=[group,{**group,"pending_change":True}]):
            self.assertEqual(self.tick(paused=True,manual="stop"),"group_change_pending")
        self.assertEqual(self.api.posts,[])

    def test_mutation_http_status_is_journaled(self):
        self.job()
        with patch.object(self.api,"mutate",side_effect=MutationRejected(429)):
            self.assertEqual(self.tick(),"start_pending_confirmation")
        self.assertEqual(self.life.snapshot()["mutation_error"],
                         {"action":"start","kind":"MutationRejected","http_status":429})

    def test_cpu_only_intake_still_blocks_gpu_cold_start(self):
        self.job()
        req=JobRequest.model_validate({"request_id":"c"*32,
          "input":{"source":"https://drive.google.com/file/d/abcdef123456789/view"},
          "settings":{"kind":"extractor","mode":"manual","gpu_clip_extraction":False,
                      "ranges":[{"start_ms":0,"end_ms":1000}]}})
        jid=self.store.create(req)["id"]
        self.assertEqual(self.tick(),"waiting_for_drive_or_reconciliation")
        self.assertEqual(self.api.posts,[])
        self.store.transition(jid,"awaiting_input","staging","intake")
        self.store.transition(jid,"staging","ready","verified")
        self.assertEqual(self.tick(),"start_pending_confirmation")

    def test_download_units_and_fresh_recheck(self):
        self.job();self.api.state="deploying";self.api.item["pulling_progress"]=.30
        self.assertEqual(self.tick(),"downloading_healthy")
        self.assertEqual(self.life.snapshot()["progress"],30)
        self.api.item.update(update_time=stamp(950),pulling_progress=.01)
        self.api.fresh={**self.api.item,"pulling_progress":.12}
        self.assertEqual(self.tick(),"downloading_healthy")
        self.assertEqual(self.api.posts,[])
    def test_reallocation_budget_and_restart(self):
        self.job();self.api.state="deploying"
        for i in range(3):
            self.api.item["version"]=i+1
            self.assertEqual(self.tick(35),"reallocate_pending_confirmation")
        self.api.item["version"]=4
        self.assertEqual(self.tick(35),"retry_cycle_cooldown")
        deadline=self.life.snapshot()["retry_after"]
        self.life=Lifecycle(self.store,self.cfg,self.api,self.worker,lambda:self.now)
        self.assertEqual(self.tick(10),"retry_cycle_cooldown")
        self.now=deadline+1
        self.assertEqual(self.tick(),"reallocate_pending_confirmation")
        self.assertEqual(len(self.api.posts),4)
        self.assertEqual(self.tick(40),"waiting_for_reallocation")
        self.assertEqual(len(self.api.posts),4)
    def test_idle_stop_drains_and_confirms(self):
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.worker.metrics["undelivered"]=1
        self.assertEqual(self.tick(),"worker_busy")
        self.worker.metrics["undelivered"]=0
        self.assertEqual(self.tick(),"idle_countdown")
        self.assertEqual(self.tick(59),"idle_countdown")
        self.assertEqual(self.tick(4),"stop_pending_confirmation")
        self.assertEqual(self.tick(),"stop_pending_confirmation")
        self.api.state="stopped"
        self.assertEqual(self.tick(),"stopped")
        self.assertEqual(self.api.posts,[("stop",None)])
    def test_deleted_requests_do_not_block_idle_stop(self):
        jid=self.job()
        with self.store.admission():self.store.delete_request(jid)
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.assertEqual(self.tick(),"idle_countdown")
        self.assertEqual(self.tick(61),"stop_pending_confirmation")
    def test_idle_reset_on_restart(self):
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.assertEqual(self.tick(),"idle_countdown")
        self.life=Lifecycle(self.store,self.cfg,self.api,self.worker,lambda:self.now)
        self.assertEqual(self.tick(70),"idle_countdown")
        self.assertEqual(self.api.posts,[])
    def test_manual_no_reallocate(self):
        self.job();self.cfg.auto_start=False;self.api.state="deploying"
        self.assertEqual(self.tick(manual="start"),"slow_download_no_reallocation")
        self.assertEqual(self.api.posts,[])
    def test_uncertain_metrics_no_stop(self):
        self.api.state="running";self.api.item.update(state="running",ready=True)
        self.worker.metrics["staging"]=None
        self.assertEqual(self.tick(100),"worker_busy")
        self.assertEqual(self.api.posts,[])

    def test_fresh_group_passes_real_scheduler_and_lifecycle_construction(self):
        import httpx
        from app.modules.studio.scheduler import authorized
        for name in ("clipcutter-gpu","clipcutter-gpu-fresh"):
            with self.subTest(group=name):
                cfg=GPUSettings(salad_organization="voice-generation",salad_project="default",
                    salad_container_group=name,worker_gateway="https://fresh.salad.cloud")
                path="/organizations/voice-generation/projects/default/containers/"+name
                env={"CLIPCUTTER_SCHEDULER_ENABLED":"1","CLIPCUTTER_LIFECYCLE_ENABLED":"1",
                     "CLIPCUTTER_APPROVED_OWNER":"owner","CLIPCUTTER_APPROVED_SALAD_GROUP":path,
                     "CLIPCUTTER_APPROVED_WORKER_GATEWAY":"https://fresh.salad.cloud"}
                requests=[]
                def response(req):
                    requests.append(req)
                    return httpx.Response(200,json={"current_state":{"status":"stopped"}})
                with patch.dict("os.environ",env,clear=True):
                    self.assertTrue(authorized(self.store,cfg))
                    api=SaladAPI(cfg,"synthetic-key",transport=httpx.MockTransport(response))
                    try:
                        self.assertEqual(api.group()["current_state"]["status"],"stopped")
                        self.assertEqual([(r.method,r.url.path) for r in requests],[("GET","/api/public"+path)])
                    finally:api.close()
                    with patch.dict("os.environ",{"CLIPCUTTER_APPROVED_SALAD_GROUP":path+"-other"}):
                        self.assertFalse(authorized(self.store,cfg))
                        with self.assertRaises(LifecycleError):SaladAPI(cfg,"synthetic-key")

    def test_lifecycle_never_contacts_unapproved_group_or_disabled_gate(self):
        cfg=GPUSettings(salad_organization="voice-generation",salad_project="default",
                        salad_container_group="clipcutter-gpu-fresh")
        path="/organizations/voice-generation/projects/default/containers/"
        env={"CLIPCUTTER_LIFECYCLE_ENABLED":"1","CLIPCUTTER_APPROVED_SALAD_GROUP":path+"clipcutter-gpu-fresh"}
        for changes,key,group in (({},"",cfg.salad_container_group),
                                  ({"CLIPCUTTER_LIFECYCLE_ENABLED":"0"},"key",cfg.salad_container_group),
                                  ({"CLIPCUTTER_APPROVED_SALAD_GROUP":path+"concat-test-v1"},"key","concat-test-v1")):
            with self.subTest(changes=changes,group=group),patch.dict("os.environ",env|changes,clear=True):
                with patch("app.modules.studio.lifecycle.httpx.Client") as client:
                    with self.assertRaises(LifecycleError):
                        SaladAPI(cfg.model_copy(update={"salad_container_group":group}),key)
                    client.assert_not_called()

    def test_live_gate_default_off(self):
        with patch.dict("os.environ",{},clear=True):
            with self.assertRaises(LifecycleError):SaladAPI(self.cfg,"x"*32)

if __name__=="__main__":unittest.main()
