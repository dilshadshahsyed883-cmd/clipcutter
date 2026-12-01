import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile
from fastapi import HTTPException
from app.modules.studio.store import Store,safe_dir
from app.modules.studio.contracts import JobRequest
from app.modules.studio.dispatch import Dispatcher
from app.modules.studio.bulk_outputs import summary,make_all_zip,DeleteAll,delete_all,pending_delete,purge_deleted
from test_reference_review import Fake,VIDEO

class BulkOutputsTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve();self.s=Store("owner",self.base)
        self.d=Dispatcher(self.s,Fake());self.addCleanup(self.d.close)

    def job(self,key,phase="acknowledged"):
        req=JobRequest.model_validate({"request_id":key*32,"input":{"source":"https://drive.google.com/file/d/abcdef123456789/view"},
          "settings":{"kind":"extractor","mode":"manual","ranges":[{"start_ms":0,"end_ms":1000}],"gpu_clip_extraction":False}})
        jid=self.s.create(req)["id"]
        self.s.transition(jid,"awaiting_input","staging","intake")
        self.s.transition(jid,"staging","ready","verified")
        root=safe_dir(safe_dir(self.s.root/"inputs")/jid);(root/"source-0001.mp4").write_bytes(VIDEO)
        import json
        (root/"manifest.json").write_text(json.dumps({"version":1,"files":[{"role":"source","file":"source-0001.mp4","size":len(VIDEO),"sha256":hashlib.sha256(VIDEO).hexdigest()}]}))
        self.d.prepare(jid)
        self.s.transition(jid,"ready","processing","processing")
        self.s.transition(jid,"processing","delivering","delivering")
        dest=safe_dir(safe_dir(self.s.root/"outputs")/jid)
        (dest/"clip_001.mp4").write_bytes(VIDEO)
        self.s.publish_verified_outputs(jid,[{"name":"clip_001.mp4","size":len(VIDEO),"sha256":hashlib.sha256(VIDEO).hexdigest(),"media_type":"video/mp4"}])
        self.d._phase(jid,phase)
        return jid

    def test_both_zip_layouts_and_duplicate_names(self):
        self.job("a");self.job("b")
        self.assertEqual(summary(self.s)["clips"],2)
        for layout in ("single","separate"):
            with patch("app.modules.studio.bulk_outputs.RESERVE",0):
                p=make_all_zip(self.s,layout)
            with zipfile.ZipFile(p) as z:
                names=z.namelist()
                self.assertEqual(len(set(names)),2)
                self.assertEqual(all("/" in n for n in names),layout=="separate")
                self.assertEqual([z.read(n) for n in names],[VIDEO,VIDEO])
            p.unlink()

    def test_confirmed_delete_and_restart_cleanup(self):
        first=self.job("a");held=self.job("b","published")
        snap=summary(self.s)
        self.assertEqual(snap["held_jobs"],1)
        with self.assertRaises(HTTPException):
            delete_all(self.s,DeleteAll(confirmation="delete_all",snapshot="0"*64))
        result=delete_all(self.s,DeleteAll(confirmation="delete_all",snapshot=snap["snapshot"]))
        self.assertEqual(result["deleted_ids"],[first])
        self.assertEqual(self.s.get(held)["state"],"completed")
        self.assertEqual(self.s.get(first)["state"],"deleted")
        restarted=Store("owner",self.base)
        self.assertEqual(pending_delete(restarted),first)
        self.assertTrue(purge_deleted(restarted,first))
        self.assertFalse((self.s.root/"outputs"/first).exists())
        self.assertFalse((self.s.root/"inputs"/first).exists())
        self.assertTrue((self.s.root/"outputs"/held/"clip_001.mp4").exists())
        self.assertIsNone(pending_delete(restarted))
        self.assertFalse(purge_deleted(restarted,first))
        self.assertEqual(summary(Store("other",self.base))["jobs"],0)
