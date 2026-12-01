import os
from threading import Event
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from app.modules.studio.gpu import GPUSettings
from app.modules.studio.store import Store
from app.modules.studio.scheduler import Control,authorized,Scheduler,policy_only_change
from app.modules.studio.dispatch import DispatchError
from app.modules.studio.lifecycle import LifecycleError
from test_gpu_dispatch import DispatchTests,Fake,request
from test_gpu_lifecycle import FakeSalad

class SchedulerControlTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.store=Store("owner",Path(tmp.name).resolve())
        self.cfg=GPUSettings(salad_organization="voice-generation",salad_project="default",
             salad_container_group="clipcutter-gpu",worker_gateway="https://example.salad.cloud")
        self.c=Control(self.store)
    def test_reload_only_policy_not_target(self):
        self.assertTrue(policy_only_change(self.cfg,self.cfg.model_copy(update={"auto_start":True,"image_pull_threshold":12})))
        self.assertFalse(policy_only_change(self.cfg,self.cfg.model_copy(update={"worker_gateway":"https://other.salad.cloud"})))
        self.assertTrue(policy_only_change(self.cfg,self.cfg.model_copy(update={"parallel":2})))


    def test_approved_fresh_group_retains_exact_destination_gates(self):
        fresh=self.cfg.model_copy(update={"salad_container_group":"clipcutter-gpu-fresh",
                                         "worker_gateway":"https://fresh.salad.cloud"})
        env={"CLIPCUTTER_SCHEDULER_ENABLED":"1","CLIPCUTTER_LIFECYCLE_ENABLED":"1",
             "CLIPCUTTER_APPROVED_OWNER":"owner",
             "CLIPCUTTER_APPROVED_SALAD_GROUP":"/organizations/voice-generation/projects/default/containers/clipcutter-gpu-fresh",
             "CLIPCUTTER_APPROVED_WORKER_GATEWAY":"https://fresh.salad.cloud"}
        with patch.dict(os.environ,env,clear=True):
            self.assertTrue(authorized(self.store,fresh))
            self.assertFalse(authorized(self.store,self.cfg))
            self.assertFalse(authorized(self.store,fresh.model_copy(update={"worker_gateway":"https://other.salad.cloud"})))
            self.assertFalse(authorized(self.store,fresh.model_copy(update={"salad_container_group":"clipcutter-gpu-other"})))
            with patch.dict(os.environ,{"CLIPCUTTER_APPROVED_OWNER":"other"}):
                self.assertFalse(authorized(self.store,fresh))
            with patch.dict(os.environ,{"CLIPCUTTER_APPROVED_SALAD_GROUP":"/organizations/voice-generation/projects/default/containers/concat-test-v1"}):
                self.assertFalse(authorized(self.store,fresh.model_copy(update={"salad_container_group":"concat-test-v1"})))

    def test_default_gate(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertFalse(authorized(self.store,self.cfg))
            with self.assertRaises(LifecycleError):self.c.command("start",self.cfg)
    def test_durable_commands(self):
        env={"CLIPCUTTER_SCHEDULER_ENABLED":"1","CLIPCUTTER_LIFECYCLE_ENABLED":"1","CLIPCUTTER_APPROVED_OWNER":"owner",
          "CLIPCUTTER_APPROVED_SALAD_GROUP":"/organizations/voice-generation/projects/default/containers/clipcutter-gpu",
          "CLIPCUTTER_APPROVED_WORKER_GATEWAY":"https://example.salad.cloud"}
        with patch.dict(os.environ,env,clear=True):
            self.assertTrue(authorized(self.store,self.cfg))
            with self.assertRaises(LifecycleError):self.c.command("start",self.cfg)
            self.c.mark("ready")
            self.assertEqual(self.c.command("start",self.cfg)["action"],"start")
            self.c.mark("ready","start")
            self.assertTrue(self.c.command("pause",self.cfg)["paused"])
            self.assertTrue(Control(self.store).snapshot()["paused"])
            self.assertFalse(self.c.command("resume",self.cfg)["paused"])
            self.assertTrue(self.c.command("stop",self.cfg)["paused"])
            with self.assertRaises(LifecycleError):self.c.command("resume",self.cfg)
            self.assertEqual(self.c.command("retry",self.cfg)["action"],"stop")
            self.c.mark("stopped","stop")
            self.assertIsNone(self.c.snapshot()["action"])

    def test_manual_power_controls_keep_queue_pause_and_stop_supersedes_start(self):
        env={"CLIPCUTTER_SCHEDULER_ENABLED":"1","CLIPCUTTER_LIFECYCLE_ENABLED":"1","CLIPCUTTER_APPROVED_OWNER":"owner",
          "CLIPCUTTER_APPROVED_SALAD_GROUP":"/organizations/voice-generation/projects/default/containers/clipcutter-gpu",
          "CLIPCUTTER_APPROVED_WORKER_GATEWAY":"https://example.salad.cloud"}
        with patch.dict(os.environ,env,clear=True):
            self.c.mark("stopped")
            self.c.set_paused(True)
            start=self.c.command("start",self.cfg)
            self.assertTrue(start["paused"])
            self.assertEqual(start["action"],"start")
            self.assertEqual(self.c.set_paused(True)["action"],"start")
            stop=self.c.command("stop",self.cfg)
            self.assertTrue(stop["paused"])
            self.assertEqual(stop["action"],"stop")
            with self.assertRaises(LifecycleError):self.c.command("start",self.cfg)
            self.c.mark("stopped","stop")
            self.assertTrue(self.c.command("start",self.cfg)["paused"])

class PipelineLaneTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.store=Store("owner",Path(tmp.name).resolve())
        self.cfg=GPUSettings(parallel=2)
        self.scheduler=Scheduler(self.store,FakeSalad(),Fake(),self.cfg)
        self.addCleanup(self.scheduler.close)
        self.release=Event()
        self.addCleanup(self.release.set)
        self.rows=[]
        for key,phase in (("a","processing"),("b","delivering"),("c",None)):
            job=self.store.create(request(key*32))
            self.store.transition(job["id"],"awaiting_input","staging","intake")
            self.store.transition(job["id"],"staging","ready","verified",100)
            if phase:
                self.store.transition(job["id"],"ready","processing","processing")
                if phase=="delivering":
                    self.store.transition(job["id"],"processing","delivering","delivery")
            self.rows.append(dict(id=job["id"],state=phase or "ready",phase=phase,
                                  payload=json.dumps(request(key*32).model_dump()),command=None))
        self.record={"status":"worker_busy","pipeline_version":1,"concurrency":2,
                     "worker_counts":{"active_renders":1,"staging":0,"undelivered":1}}
        self.entered=[Event(),Event(),Event()]

    def fake_tick(self,jid,**options):
        index=next(i for i,row in enumerate(self.rows) if row["id"]==jid)
        self.entered[index].set()
        self.release.wait(3)
        return "ok"

    def test_three_lanes_overlap_and_keep_jobs_distinct(self):
        s=self.scheduler
        with patch.object(s,"_jobs",return_value=self.rows),patch.object(s.lifecycle,"tick",return_value="worker_busy"),patch.object(s.lifecycle,"snapshot",return_value=self.record),patch.object(s.dispatch,"tick",side_effect=self.fake_tick):
            try:
                s.tick()
                self.assertEqual(set(s.flights),{"upload","observe","delivery"})
                self.assertEqual(len({jid for jid,_ in s.flights.values()}),3)
                self.assertTrue(all(event.wait(1) for event in self.entered))
                s.control.set_paused(True)
                self.assertFalse(s._may_start(2))
            finally:self.release.set()

    def test_completed_cleanup_runs_without_gpu_readiness(self):
        s=self.scheduler
        with patch.object(s,"_jobs",return_value=[]),patch.object(s.lifecycle,"tick",return_value="stopped"),patch.object(s.lifecycle,"snapshot",return_value=self.record),patch("app.modules.studio.scheduler.pending_cleanup",return_value=self.rows[0]["id"]),patch("app.modules.studio.scheduler.cleanup_completed",return_value=True) as clean:
            s.tick()
            self.assertIn("cleanup",s.flights)
            s.flights["cleanup"][1].result(timeout=2)
            clean.assert_called_once_with(self.store,self.rows[0]["id"])

    def test_deploying_worker_holds_remote_attempts_until_ready(self):
        s=self.scheduler
        self.rows[2]["phase"]="create_intent"
        s.last_error="worker_reconcile_required: Worker HTTP 503"
        s.last_error_until=__import__("time").monotonic()+60
        with patch.object(s,"_jobs",return_value=self.rows),patch.object(s.lifecycle,"tick",return_value="downloading_healthy") as life,patch.object(s.lifecycle,"snapshot",return_value=self.record),patch.object(s.dispatch,"tick",side_effect=self.fake_tick) as dispatch:
            try:
                s.tick()
                self.assertEqual(s.flights,{})
                dispatch.assert_not_called()
                self.assertEqual(s.control.snapshot()["status"],"downloading_healthy")
                life.return_value="worker_busy"
                s.tick()
                self.assertEqual(set(s.flights),{"upload","observe","delivery"})
            finally:self.release.set()

    def test_unknown_remote_activity_does_not_admit_new_job(self):
        s=self.scheduler
        self.record["worker_counts"]["staging"]=1
        with patch.object(s,"_jobs",return_value=self.rows),patch.object(s.lifecycle,"tick",return_value="worker_busy"),patch.object(s.lifecycle,"snapshot",return_value=self.record),patch.object(s.dispatch,"tick",side_effect=self.fake_tick):
            try:
                s.tick()
                self.assertNotIn("upload",s.flights)
                self.assertIn("delivery",s.flights)
            finally:self.release.set()

class PreloadCapacityTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.store=Store("owner",Path(tmp.name).resolve())

    def row(self,key,phase):
        return dict(id=key*32,state="processing" if phase=="processing" else "ready",
                    phase=phase,command=None,payload=json.dumps(request(key*32).model_dump()))

    def select(self,limit,rows,cached=(),*,renders=None,paused=False,pipeline=1,instance="worker-a",expired=False,backlog=0):
        from time import monotonic
        s=Scheduler(self.store,FakeSalad(),Fake(),GPUSettings(parallel=limit))
        self.addCleanup(s.close)
        s.preload_instance="worker-a"
        s.preloaded={key*32:monotonic()-(20 if expired else 0) for key in cached}
        record={"status":"worker_busy","instance":instance,"pipeline_version":pipeline,"concurrency":limit,
                "worker_counts":{"active_renders":limit if renders is None else renders,
                                 "staging":sum(x["phase"]=="staging" for x in rows),"undelivered":backlog}}
        s.control.set_paused(paused)
        selected=[]
        def launch(lane,jid,**options):
            selected.append((lane,jid,options));return True
        with patch.object(s,"_jobs",return_value=rows),patch.object(s.lifecycle,"tick",return_value="worker_busy"),patch.object(s.lifecycle,"snapshot",return_value=record),patch.object(s,"_launch",side_effect=launch):
            s.tick()
        return [x for x in selected if x[0]=="upload"]

    def test_second_preload_admitted_for_one_and_two_render_slots(self):
        for limit in (1,2):
            with self.subTest(parallel=limit):
                rows=[self.row(str(i),"processing") for i in range(limit)]
                rows += [self.row("a","staging"),self.row("b",None)]
                upload=self.select(limit,rows,cached=("a",))
                self.assertEqual([x[1] for x in upload],["b"*32])
                self.assertTrue(upload[0][2]["admit"])

    def test_only_verified_preloaded_result_is_cached(self):
        from concurrent.futures import Future
        s=Scheduler(self.store,FakeSalad(),Fake(),GPUSettings())
        self.addCleanup(s.close)
        for result,expected in (("preloaded",True),("staging",False),("preloaded",True),("cancel_pending",False)):
            future=Future();future.set_result(result)
            s.flights["upload"]=("a"*32,future)
            s._reap()
            self.assertEqual("a"*32 in s.preloaded,expected)
        s.preloaded["a"*32]=0
        future=Future();future.set_exception(DispatchError("lost worker"))
        s.flights["upload"]=("a"*32,future)
        s._reap()
        self.assertNotIn("a"*32,s.preloaded)

    def test_third_preload_is_held_for_either_render_limit(self):
        for limit in (1,2):
            rows=[self.row(str(i),"processing") for i in range(limit)]
            rows += [self.row("a","staging"),self.row("b","staging"),self.row("c",None)]
            self.assertEqual(self.select(limit,rows,cached=("a","b")),[])

    def test_partial_second_upload_continues_behind_ready_preload(self):
        rows=[self.row("0","processing"),self.row("a","staging"),self.row("b","staging"),self.row("c",None)]
        self.assertEqual([x[1] for x in self.select(1,rows,cached=("a",))],["b"*32])

    def test_free_slot_starts_oldest_preload_before_new_upload(self):
        rows=[self.row("a","staging"),self.row("b","staging"),self.row("c",None)]
        self.assertEqual([x[1] for x in self.select(2,rows,cached=("a","b"),renders=1)],["a"*32])

    def test_restart_expiry_and_instance_change_revalidate_staged_job(self):
        rows=[self.row("0","processing"),self.row("a","staging"),self.row("b",None)]
        for options in ({},{"cached":("a",),"expired":True},{"cached":("a",),"instance":"worker-b"}):
            self.assertEqual([x[1] for x in self.select(1,rows,**options)],["a"*32])

    def test_pause_legacy_worker_and_output_backlog_hold_new_preload(self):
        rows=[self.row("0","processing"),self.row("a","staging"),self.row("b",None)]
        for options in ({"paused":True},{"pipeline":None}):
            self.assertEqual(self.select(1,rows,cached=("a",),**options),[])
        rows += [self.row("d","output_ready"),self.row("e","output_ready")]
        self.assertEqual(self.select(1,rows,cached=("a",),backlog=2),[])

class PauseDispatchTests(unittest.TestCase):
    def setUp(self):DispatchTests.setUp(self)
    def test_pause_no_remote_create_or_start(self):
        self.assertEqual(self.dispatch.tick(self.jid,allow_start=False),"paused")
        self.assertEqual(self.client.creates,0)
        self.assertEqual(self.dispatch.tick(self.jid),"staging")
        self.assertEqual(self.dispatch.tick(self.jid,allow_start=False),"paused")
        self.assertEqual(self.client.starts,0)
        self.assertEqual(self.dispatch.tick(self.jid),"running")
        self.client.finish()
        with patch("app.modules.studio.dispatch.RESERVE",0):
            self.assertEqual(self.dispatch.tick(self.jid,allow_start=False),"delivering")
            self.assertEqual(self.dispatch.tick(self.jid,allow_start=False),"published")
        self.assertEqual(self.dispatch.tick(self.jid,allow_start=False),"acknowledged")

if __name__=="__main__":unittest.main()
