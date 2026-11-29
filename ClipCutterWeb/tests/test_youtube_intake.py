import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock
from pydantic import ValidationError

from app.modules.studio.contracts import JobRequest, youtube_link
from app.modules.studio.intake import stage
from app.modules.studio.store import Store
from app.modules.studio import youtube

URL="https://www.youtube.com/watch?v=NMeVJDrpQO8"

class YoutubeTests(unittest.TestCase):
    def test_urls(self):
        self.assertEqual(youtube_link(URL+"&list=abc"),URL)
        self.assertEqual(youtube_link("https://youtu.be/NMeVJDrpQO8"),URL)
        for bad in ("https://youtube.com.evil.test/watch?v=NMeVJDrpQO8",
                    "http://youtube.com/watch?v=NMeVJDrpQO8","https://www.youtube.com/playlist?list=abc",
                    URL+"&v=NMeVJDrpQO8","https://www.youtube.com@evil.test/watch?v=NMeVJDrpQO8"):
            with self.subTest(bad=bad),self.assertRaises(ValueError):youtube_link(bad)

    def test_contract(self):
        p={"request_id":"a"*32,"input":{"source":URL,"source_kind":"youtube"},
           "settings":{"kind":"extractor","mode":"manual","ranges":[{"start_ms":0,"end_ms":1000}]}}
        with self.assertRaises(ValidationError):JobRequest.model_validate(p)
        p["settings"]["include_audio"]=False
        self.assertEqual(JobRequest.model_validate(p).input.source,URL)

    def test_command(self):
        args=youtube.command(URL,Path("/private"),1000)
        self.assertIn("--no-playlist",args)
        self.assertIn("bv[height<=1080][ext=mp4]",args)
        self.assertEqual(args[-2:],["--",URL])
        self.assertNotIn("--cookies-from-browser",args)

    def test_stage_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Store("owner",Path(tmp).resolve())
            def job(key):
                return s.create(JobRequest.model_validate({"request_id":key*32,
                    "input":{"source":URL,"source_kind":"youtube"},"settings":{"kind":"analyzer"}}))["id"]
            def fake(store,url,target,remaining,progress=None):
                data=b"\x00\x00\x00\x18ftypmp42"
                target.write_bytes(data)
                return {"name":"source.mp4","size":len(data),"sha256":hashlib.sha256(data).hexdigest(),
                        "md5":hashlib.md5(data,usedforsecurity=False).hexdigest()}
            jid=job("a")
            with patch("app.modules.studio.youtube.download",side_effect=fake):
                stage(s,jid)
            self.assertEqual(s.get(jid)["state"],"ready")
            m=json.loads((s.root/"inputs"/jid/"manifest.json").read_text())
            self.assertEqual(m["files"][0]["youtube_id"],"NMeVJDrpQO8")
            bad=job("b")
            with patch("app.modules.studio.youtube.download",side_effect=RuntimeError("YouTube authentication rejected")):
                stage(s,bad)
            self.assertEqual(s.get(bad)["state"],"failed")
            self.assertTrue(s.get(bad)["message"].startswith("YouTube intake:"))

    def test_private_proxy_routes_and_config(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            primary=root/"primary.json"
            fallback=root/"fallback.json"
            profile={"enabled":True,"active_id":"one","profiles":[
                {"id":"one","host":"proxy.example","port":8080,"username":"a:b","password":"p@ss"}]}
            primary.write_text(json.dumps(profile))
            primary.chmod(0o600)
            with patch.object(youtube,"PROXY_CONFIG",primary),patch.object(youtube,"FALLBACK_PROXY_CONFIG",fallback):
                self.assertEqual(youtube.download_routes(),["http://a%3Ab:p%40ss@proxy.example:8080"])
                fallback.write_text(json.dumps(profile))
                fallback.chmod(0o600)
                self.assertEqual(len(youtube.download_routes()),1)
                profile["profiles"][0]["host"]="fallback.example"
                fallback.write_text(json.dumps(profile))
                self.assertEqual(len(youtube.download_routes()),2)
                config=youtube.attempt_config(root,youtube.download_routes()[0])
                self.assertEqual(config.stat().st_mode & 0o777,0o600)
                args=youtube.command(URL,root,1000,"tv,web_safari",config)
                self.assertIn("youtube:player_client=tv,web_safari",args)
                self.assertNotIn("p%40ss"," ".join(args))
                self.assertIn("bv[height<=1080][ext=mp4]",args)
                fallback.chmod(0o644)
                with self.assertRaisesRegex(RuntimeError,"invalid or unsafe"):
                    youtube.download_routes()

    def test_bounded_fallback_and_fatal_errors(self):
        self.assertEqual(list(youtube.playback_attempts(["a","b"])),[
            (0,"a","default"),(0,"a","tv,web_safari"),
            (1,"b","default"),(1,"b","tv,web_safari")])
        for error,kind in [(b"HTTP Error 429","rate"),(b"HTTP Error 403","denied"),
                           (b"407 Proxy Authentication","proxy_auth"),
                           (b"Tunnel connection failed: 503","transport"),
                           (b"Sign in to confirm","auth")]:
            self.assertEqual(youtube.failure_kind(error.lower()),kind)

    def test_download_attempts_and_verification(self):
        cases=[
            ([b"Tunnel connection failed: 503",None],["default","default"],None),
            ([b"Sign in to confirm",None],["default","tv,web_safari"],None),
            ([b"HTTP Error 429"],["default"],"rate limited"),
        ]
        for errors,expected,final_error in cases:
            with self.subTest(errors=errors),tempfile.TemporaryDirectory() as td:
                root=Path(td)
                store=Store("owner",root)
                target=root/"source.mp4"
                calls=[]
                def spawn(args,**kwargs):
                    client=args[args.index("--extractor-args")+1].split("=")[1] if "--extractor-args" in args else "default"
                    calls.append(client)
                    error=errors[len(calls)-1]
                    proc=MagicMock()
                    proc.poll.return_value=0 if error is None else 1
                    proc.returncode=proc.poll.return_value
                    if error is not None:
                        kwargs["stderr"].write(error)
                    else:
                        Path(args[args.index("-o")+1].replace("%(ext)s","mp4")).write_bytes(b"video")
                    return proc
                with patch.object(youtube,"available",return_value=True), \
                     patch.object(youtube,"cookie_bytes",return_value=b"private"), \
                     patch.object(youtube,"download_routes",return_value=["primary","fallback"]), \
                     patch.object(youtube,"safe_dir",return_value=root), \
                     patch.object(youtube.shutil,"disk_usage",return_value=MagicMock(free=20_000_000_000)), \
                     patch.object(youtube.subprocess,"Popen",side_effect=spawn), \
                     patch.object(youtube,"verify") as verify:
                    if final_error:
                        with self.assertRaisesRegex(RuntimeError,final_error):
                            youtube.download(store,URL,target,1000)
                        verify.assert_not_called()
                    else:
                        result=youtube.download(store,URL,target,1000)
                        self.assertEqual(result["sha256"],hashlib.sha256(b"video").hexdigest())
                        self.assertEqual(target.read_bytes(),b"video")
                        verify.assert_called_once()
                self.assertEqual(calls,expected)
