import os
import unittest
from unittest.mock import patch
import httpx
from pydantic import ValidationError
from app.modules.studio.gpu import GPUSettings, GPUUpdate, GPUStore, image_pull_percent, read_status, group_path, group_blocker
from app.modules.studio.store import Store
import test_admin_security

API="/api/v1/gpu"
class GPUContractTests(unittest.TestCase):
    def test_trusted_image_rotation_policy(self):
        repo="ghcr.io/dilshadshahsyed883-cmd/clipcutter-gpu-private-test"
        group={"replicas":1,"autostart_policy":False,"scheduled_scaling_enabled":False}
        old=repo+"@sha256:"+"1"*64
        for image in (old,repo+"@sha256:"+"2"*64,repo+":"+"a"*40):
            self.assertIsNone(group_blocker({**group,"container":{"image":image}},old))
        for image in (None,repo+":latest",repo+"-fake@sha256:"+"2"*64,"docker.io/other/image:latest"):
            self.assertEqual(group_blocker({**group,"container":{"image":image}},old),"untrusted_gpu_image")


    def test_clipcutter_group_family_is_bounded_and_shared(self):
        from app.modules.studio.gpu import clipcutter_group_name
        for name in ("clipcutter-gpu","clipcutter-gpu-fresh","clipcutter-gpu-duplicate"):
            self.assertTrue(clipcutter_group_name(name))
        for name in (None,"concat-test-v1","clipcutter-gpufresh","clipcutter-gpu-","clipcutter-gpu--fresh","clipcutter-gpu-"+("a"*60)):
            self.assertFalse(clipcutter_group_name(name))

    def test_defaults_and_units(self):
        cfg=GPUSettings()
        self.assertEqual((cfg.auto_start,cfg.image_pull_threshold,cfg.image_pull_seconds,cfg.salad_max_reallocations,cfg.salad_reallocate_cooldown),(False,8,20,3,30))
        for value,expected in ((.30,30),(30,30),(1.0,100),(0,0),(None,None),(True,None),(-1,None),(101,None),(float("nan"),None)):
            self.assertEqual(image_pull_percent(value),expected)
        for change in ({"salad_max_reallocations":4},{"image_pull_threshold":0},{"image_pull_seconds":4},{"parallel":3},{"salad_organization":"../other"},{"worker_gateway":"http://example.org"},{"worker_key":"x"*16}):
            with self.assertRaises(ValidationError): GPUUpdate.model_validate(change)

    def test_worker_display_status_preserves_progress_and_persistent_errors(self):
        from app.modules.studio.gpu import worker_display_status
        cfg=GPUSettings()
        def show(status,record=None,group="deploying",since=990):
            return worker_display_status({"status":status,"online":True,"status_since":since},
                                         record or {},{"status":group},cfg,1000)
        self.assertEqual(show("downloading_healthy",{"progress":45}),"Deploying – Downloading 45%")
        self.assertEqual(show("reallocate_pending_confirmation",{"attempts":2}),"Reallocating – Attempt 2/3")
        self.assertEqual(show("retry_cycle_cooldown",{"retry_after":1240}),"Cooldown – 240 seconds remaining")
        self.assertEqual(show("start_pending_confirmation",group="stopped"),"Starting Worker – Waiting for confirmation")
        error="worker_reconcile_required: Worker HTTP 503 (GET /api/capabilities)"
        self.assertEqual(show(error),"Deploying")
        self.assertEqual(show(error,group="running"),"Reconnecting – Worker temporarily unavailable")
        self.assertIn("HTTP 503",show(error,since=900))
        self.assertIn("timed out",show("start_confirmation_timed_out"))
        self.assertIn("capacity",show("worker_capacity_mismatch"))
        self.assertEqual(show("ready",group="running"),"Worker Ready – Waiting for jobs")

    def test_fixed_origin_read_only_status_and_no_secrets(self):
        cfg=GPUSettings(salad_organization="org",salad_project="proj",salad_container_group="clip-group")
        requests=[]
        key="s"*32
        def response(req):
            requests.append((req.method,str(req.url)))
            self.assertEqual(req.headers["Salad-Api-Key"],key)
            self.assertEqual(req.url.host,"api.salad.com")
            if req.url.path.endswith("/instances"):
                return httpx.Response(200,json={"instances":[{"id":"test","state":"downloading","ready":False,"pulling_progress":.30}]})
            return httpx.Response(200,json={"current_state":{"status":"running"},"replicas":1,"autostart_policy":False,"scheduled-scaling-enabled":True,"scaling-actions":[],"secret":key})
        client=httpx.Client(transport=httpx.MockTransport(response),follow_redirects=False)
        with patch("app.modules.studio.gpu.httpx.Client",return_value=client):
            result=read_status(cfg,key)
        self.assertTrue(result["dedicated_group_compatible"])
        self.assertEqual(result["instances"][0]["pulling_progress"],30)
        self.assertFalse(result["dispatch_enabled"])
        self.assertNotIn(key,str(result))
        self.assertEqual([x[0] for x in requests],["GET","GET"])

class GPUWebTests(unittest.TestCase):
    setUp=test_admin_security.LocalAdminSecurityTests.setUp
    _form=test_admin_security.LocalAdminSecurityTests._form
    _login=test_admin_security.LocalAdminSecurityTests._login
    _signed_in=test_admin_security.LocalAdminSecurityTests._signed_in
    _post=test_admin_security.LocalAdminSecurityTests._post

    def test_extractor_defaults_api(self):
        path=API+"/extractor-defaults"
        self.assertEqual(self.client.get(path).status_code,401)
        csrf=self._signed_in()
        self.assertIn("Extractor Defaults",self.client.get("/studio/gpu-config").text)
        data={"output_folder":"https://drive.google.com/drive/folders/abcdef123456789","reference_mode":"upload","mode":"manual","threshold":.65,"scan_quality":"thorough"}
        self.assertEqual(self._post(path,"invalid",data).status_code,403)
        self.assertEqual(self._post(path,csrf,data).status_code,200)
        self.assertEqual(self.client.get("/api/v1/studio/extractor-defaults").json(),{**data,"cut_mode":"copy","include_audio":True,"auto_approve_export":True})
        prefs={"cut_mode":"smart","include_audio":False,"auto_approve_export":False}
        self.assertEqual(self._post("/api/v1/studio/extractor-preferences",csrf,prefs).status_code,200)
        self.assertEqual(self._post(path,csrf,data).status_code,200)
        self.assertEqual(self.client.get("/api/v1/studio/extractor-defaults").json(),{**data,**prefs})
        self.assertEqual(self._post(path,csrf,{"threshold":2}).status_code,422)
        self.assertEqual(self._post(path,csrf,{}).json()["reference_mode"],"library")
        self.assertEqual(self.client.get(path).json()["threshold"],.4)
        self.assertEqual(self.client.get(path).json()["cut_mode"],"smart")
        self.assertFalse(self.client.get(path).json()["include_audio"])
        self.assertFalse(self.client.get(path).json()["auto_approve_export"])

    def test_web_proxy_management(self):
        path=API+"/youtube-proxy"
        self.assertEqual(self.client.get(path).status_code,401)
        csrf=self._signed_in()
        self.assertIn("YouTube Download Proxy",self.client.get("/studio/gpu-config").text)
        profile={"name":"My proxy","host":"proxy.example.com","port":8080,"username":"user","password":"private-secret"}
        self.assertEqual(self._post(path+"/profiles","invalid",profile).status_code,403)
        bad=self._post(path+"/profiles",csrf,{**profile,"host":"127.0.0.1"})
        self.assertEqual(bad.status_code,422)
        self.assertNotIn(profile["password"],bad.text)
        saved=self._post(path+"/profiles",csrf,profile)
        self.assertEqual(saved.status_code,200,saved.text)
        self.assertNotIn(profile["password"],saved.text)
        pid=saved.json()["profiles"][0]["id"]
        self.assertEqual(saved.json()["active_id"],pid)
        selected=self._post(path+"/profiles/"+pid+"/activate",csrf)
        self.assertEqual(selected.status_code,200,selected.text)
        self.assertEqual(self.client.get(path).json()["active_id"],pid)
        with patch("app.modules.studio.proxy.ProxyStore.test",return_value={"ok":True,"exit_ip":"8.8.8.8"}):
            self.assertEqual(self._post(path+"/profiles/"+pid+"/test","invalid").status_code,403)
            tested=self._post(path+"/profiles/"+pid+"/test",csrf)
            self.assertEqual(tested.json()["exit_ip"],"8.8.8.8")
        self.assertNotIn(profile["password"],self.client.get(path).text)
        response=self.client.delete(path+"/profiles/"+pid,headers={"X-CSRF-Token":csrf,"Origin":str(self.client.base_url).rstrip("/")})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["active_id"],"")

    def test_cached_status_never_calls_salad(self):
        self._signed_in()
        with patch("app.modules.studio.gpu.read_status",side_effect=AssertionError("external call")):
            self.assertEqual(self.client.get(API+"/status/cached").status_code,200)

    def test_configuration_persistence_and_action_gate(self):
        for path in ("/studio/gpu-config",API+"/config",API+"/status"):
            self.assertEqual(self.client.get(path).status_code,401)
        csrf=self._signed_in()
        for path in ("/studio/extractor","/studio/gpu-config"):
            response=self.client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertIn("GPU Config",response.text)
        self.assertEqual(self.client.get("/studio/analyzer").status_code,404)
        self.assertIn("Save Automation Settings",self.client.get("/studio/gpu-config").text)
        data={"auto_start":True,"image_pull_threshold":12,"salad_organization":"org","salad_project":"proj","salad_container_group":"clip-group","salad_key":"secret-"+"x"*32,"worker_key":"worker-"+"y"*32}
        self.assertEqual(self._post(API+"/config","invalid",data).status_code,403)
        response=self._post(API+"/config",csrf,data)
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json()["salad_key_configured"])
        self.assertNotIn(data["salad_key"],response.text)
        self.assertNotIn(data["worker_key"],response.text)
        self.assertEqual(GPUStore(Store("owner")).public()["image_pull_threshold"],12)
        self.assertEqual(GPUStore(Store("another")).public()["image_pull_threshold"],8)
        invalid=self._post(API+"/config",csrf,{**data,"worker_key":"short-secret"})
        self.assertEqual(invalid.status_code,422)
        self.assertNotIn("short-secret",invalid.text)
        for action in ("start","stop","retry"):
            self.assertEqual(self._post(API+"/actions/"+action,csrf).status_code,409)
        self.assertTrue(self._post(API+"/actions/pause",csrf).json()["paused"])
        self.assertTrue(self.client.get("/api/v1/studio/requests?kind=extractor").json()["paused"])
        self.assertFalse(self._post(API+"/actions/resume",csrf).json()["paused"])
