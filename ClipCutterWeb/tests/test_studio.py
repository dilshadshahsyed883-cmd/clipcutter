"""Source-level web-only request and receipt boundary tests."""
import hashlib
import tempfile
from pathlib import Path
import unittest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from app.main import create_app
from app.modules.studio.contracts import JobRequest
from app.modules.studio.store import Store
from app.modules.studio.defaults import DefaultsStore, ExtractorDefaults, ExtractorPreferences, fixed_request
import test_admin_security

FILE="https://drive.google.com/file/d/abcdef123456789/view"
FOLDER="https://drive.google.com/drive/folders/abcdef123456789"
API="/api/v1/studio"

def request(kind="extractor",key="a"*32):
    settings={"kind":kind}
    if kind=="extractor": settings.update(mode="reference",reference_link=FOLDER)
    return {"input":{"source":FILE,"source_kind":"video","output_folder":FOLDER},
            "settings":settings,"request_id":key}

class ContractTests(unittest.TestCase):
    def test_both_kinds(self):
        self.assertEqual(JobRequest.model_validate(request()).settings.kind,"extractor")
        self.assertEqual(JobRequest.model_validate(request("analyzer")).settings.kind,"analyzer")
    def test_invalid_sources_and_settings(self):
        for url in ["http://drive.google.com/file/d/abcdef123456789/view","https://drive.google.com.evil.test/file/d/abcdef123456789/view","https://drive.google.com@evil.test/file/d/abcdef123456789/view","https://drive.google.com/evil"]:
            p=request();p["input"]["source"]=url
            with self.assertRaises(ValidationError):JobRequest.model_validate(p)
        p=request();p["settings"].update(mode="manual",ranges=[{"start_ms":0,"end_ms":3000},{"start_ms":1000,"end_ms":4000}])
        with self.assertRaises(ValidationError):JobRequest.model_validate(p)
        p=request();p["settings"].update(minimum_ms=4000,maximum_ms=2000)
        with self.assertRaises(ValidationError):JobRequest.model_validate(p)
        p=request("analyzer");p["settings"]["ignore_regions"]=[{"x":.9,"y":0.0,"w":.3,"h":.1}]
        with self.assertRaises(ValidationError):JobRequest.model_validate(p)
        p=request();p["owner"]="other"
        with self.assertRaises(ValidationError):JobRequest.model_validate(p)

class SimplifiedExtractorTests(unittest.TestCase):
    def test_owner_defaults_persist_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            owner=DefaultsStore(Store("owner",root))
            self.assertEqual(owner.get(),ExtractorDefaults())
            value=ExtractorDefaults(output_folder=FOLDER,reference_mode="drive",mode="manual",threshold=.65,scan_quality="thorough")
            owner.save(value)
            self.assertEqual(DefaultsStore(Store("owner",root)).get(),value)
            self.assertEqual(DefaultsStore(Store("another",root)).get(),ExtractorDefaults())
            self.assertTrue(owner.get().auto_approve_export)
            changed=owner.save_preferences(ExtractorPreferences(cut_mode="smart",include_audio=False,auto_approve_export=False))
            self.assertFalse(changed.auto_approve_export)
            self.assertFalse(owner.save_preferences(ExtractorPreferences(cut_mode="copy")).auto_approve_export)
            self.assertFalse(owner.save_config(ExtractorDefaults(threshold=.65)).auto_approve_export)
            self.assertEqual(changed.output_folder,FOLDER)
            self.assertEqual(changed.mode,"manual")
            self.assertFalse(DefaultsStore(Store("owner",root)).get().include_audio)
            self.assertEqual(DefaultsStore(Store("another",root)).get().cut_mode,"copy")
            owner.save(ExtractorDefaults())
            self.assertEqual(owner.get(),ExtractorDefaults())
            with self.assertRaises(ValidationError):ExtractorDefaults(output_folder=FILE)

    def test_fixed_settings_and_youtube_exception(self):
        p=request()
        p["settings"].update(gpu_clip_extraction=True,cut_mode="copy",stitched=True,include_audio=False,quality=75,max_short_side=720,framing="dynamic")
        original=JobRequest.model_validate(p)
        settings=fixed_request(original).settings
        self.assertEqual((settings.gpu_clip_extraction,settings.cut_mode,settings.stitched,settings.include_audio,settings.quality,settings.max_short_side,settings.framing,settings.minimum_ms,settings.maximum_ms),(False,"copy",False,False,100,0,"whole",None,None))
        self.assertTrue(original.settings.gpu_clip_extraction)
        p["input"].update(source="https://www.youtube.com/watch?v=NMeVJDrpQO8",source_kind="youtube")
        self.assertFalse(fixed_request(JobRequest.model_validate(p)).settings.include_audio)
        p["settings"]["include_audio"]=True
        self.assertTrue(fixed_request(JobRequest.model_validate(p)).settings.include_audio)

class LedgerTests(unittest.TestCase):
    def test_batch_rename_persistence_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            s=Store("owner",root);other=Store("other",root)
            job=s.create(JobRequest.model_validate(request()));jid=job["id"]
            self.assertEqual(s.rename_batch(jid,"  Custom batch  ")["batch_name"],"Custom batch")
            with Store("owner",root).connect() as c:
                self.assertEqual(c.execute("SELECT name FROM request_batch_names WHERE job_id=?",(jid,)).fetchone()[0],"Custom batch")
            self.assertEqual(s.get(jid),job)
            with self.assertRaises(HTTPException):other.rename_batch(jid,"Other")
            with self.assertRaises(HTTPException):s.rename_batch(jid,"bad\nname")
            self.assertIsNone(s.rename_batch(jid,"")["batch_name"])

    def test_persistence_and_verified_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            s=Store("owner",root); other=Store("other",root)
            job=s.create(JobRequest.model_validate(request()))
            jid=job["id"];self.assertEqual(job["state"],"awaiting_input")
            self.assertEqual(Store("owner",root).get(jid),job)
            self.assertEqual(s.create(JobRequest.model_validate(request()))["id"],jid)
            with self.assertRaises(HTTPException):other.get(jid)
            self.assertEqual(s.output_list(jid),[])
            for a,b in [("awaiting_input","staging"),("staging","ready"),("ready","processing"),("processing","delivering")]:
                s.transition(jid,a,b,"Actual event")
            out=s.root/"outputs"/jid;out.mkdir(parents=True,mode=0o700)
            (out/"result.json").write_bytes(b"{}")
            manifest=[{"name":"result.json","size":2,"sha256":"0"*64,"media_type":"application/json"}]
            with self.assertRaises(ValueError):s.publish_verified_outputs(jid,manifest)
            self.assertEqual(s.output_list(jid),[])
            manifest[0]["sha256"]=hashlib.sha256(b"{}").hexdigest()
            self.assertEqual(s.publish_verified_outputs(jid,manifest)["state"],"completed")
            self.assertEqual(s.output_path(jid,"result.json")[0],out/"result.json")
            with self.assertRaises(HTTPException):other.output_path(jid,"result.json")
            with self.assertRaises(HTTPException):s.output_path(jid,"../result.json")
            with self.assertRaises(HTTPException):s.cancel(jid)

class StudioWebTests(unittest.TestCase):
    setUp=test_admin_security.LocalAdminSecurityTests.setUp
    _form=test_admin_security.LocalAdminSecurityTests._form
    _login=test_admin_security.LocalAdminSecurityTests._login
    _signed_in=test_admin_security.LocalAdminSecurityTests._signed_in
    _post=test_admin_security.LocalAdminSecurityTests._post

    def test_simple_page_and_fixed_submission(self):
        csrf=self._signed_in()
        html=self.client.get("/studio/extractor").text
        self.assertNotIn('data-view="queue"',html)
        self.assertIn('id="studio-queue"',html)
        self.assertIn('data-view="results"',html)
        for name in ("gpu_clip_extraction","stitched","quality","max_short_side","framing"):
            self.assertNotIn('name="'+name+'"',html)
        for name in ("cut_mode","include_audio"):
            self.assertIn('name="'+name+'"',html)
        p=request()
        p["settings"].update(gpu_clip_extraction=False,quality=70,include_audio=False,cut_mode="smart")
        response=self._post(API+"/requests",csrf,p)
        self.assertEqual(response.status_code,201,response.text)
        settings=response.json()["settings"]
        self.assertFalse(settings["gpu_clip_extraction"])
        self.assertEqual(settings["quality"],100)
        self.assertFalse(settings["include_audio"])
        self.assertEqual(settings["cut_mode"],"smart")

    def test_preferences_api(self):
        csrf=self._signed_in()
        self.assertEqual(self.client.get(API+"/extractor-defaults").json()["cut_mode"],"copy")
        value={"cut_mode":"smart","include_audio":False}
        self.assertEqual(self._post(API+"/extractor-preferences","invalid",value).status_code,403)
        response=self._post(API+"/extractor-preferences",csrf,value)
        self.assertEqual(response.status_code,200,response.text)
        self.assertFalse(self.client.get(API+"/extractor-defaults").json()["include_audio"])
        self.assertEqual(self.client.get(API+"/extractor-defaults").json()["cut_mode"],"smart")

    def test_batch_rename_api(self):
        csrf=self._signed_in()
        job=self._post(API+"/requests",csrf,request()).json()
        path=API+"/requests/"+job["id"]+"/batch-name"
        headers={"X-CSRF-Token":csrf,"Origin":test_admin_security.ORIGIN}
        self.assertEqual(self.client.patch(path,json={"name":"Renamed"},headers={"X-CSRF-Token":"invalid","Origin":test_admin_security.ORIGIN}).status_code,403)
        response=self.client.patch(path,json={"name":"Renamed"},headers=headers)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.client.get(API+"/requests?kind=extractor").json()["requests"][0]["batch_name"],"Renamed")
        self.assertEqual(self.client.patch(path,json={"name":""},headers=headers).status_code,200)
        self.assertIsNone(self.client.get(API+"/requests?kind=extractor").json()["requests"][0]["batch_name"])

    def test_admission_security_and_cancel(self):
        self.assertEqual(self.client.get(API+"/requests?kind=extractor").status_code,401)
        csrf=self._signed_in()
        self.assertEqual(self._post(API+"/requests","invalid",request()).status_code,403)
        response=self._post(API+"/requests",csrf,request())
        self.assertEqual(response.status_code,201,response.text)
        job=response.json();jid=job["id"]
        self.assertEqual(job["state"],"awaiting_input")
        self.assertIsNone(job["progress"])
        self.assertEqual(self._post(API+"/requests",csrf,request()).json()["id"],jid)
        changed=request();changed["settings"]["threshold"]=.6
        self.assertEqual(self._post(API+"/requests",csrf,changed).status_code,409)
        self.assertEqual(self._post(API+"/requests",csrf,request("analyzer","b"*32)).status_code,410)
        self.assertEqual(len(self.client.get(API+"/requests?kind=extractor").json()["requests"]),1)
        self.assertEqual(len(self.client.get(API+"/requests?kind=analyzer").json()["requests"]),0)
        self.assertEqual(self.client.get(API+"/requests/"+jid+"/outputs").json(),{"outputs":[]})
        self.assertEqual(self.client.get(API+"/requests/"+jid+"/outputs/clip.mp4").status_code,404)
        self.assertFalse(self.client.get(API+"/capabilities").json()["worker_dispatch"])
        self.assertEqual(self._post(API+"/requests/"+jid+"/cancel",csrf).json()["state"],"cancelled")
        with TestClient(create_app(),base_url=test_admin_security.ORIGIN) as other:
            other.cookies.set(test_admin_security.COOKIE,self.client.cookies.get(test_admin_security.COOKIE))
            self.assertEqual(other.get(API+"/requests/"+jid).json()["state"],"cancelled")
