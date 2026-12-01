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
from app.modules.studio.proxy import ProxyStore, Profile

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
        self.assertTrue(JobRequest.model_validate(p).settings.include_audio)
        p["settings"]["include_audio"]=False
        self.assertEqual(JobRequest.model_validate(p).input.source,URL)

    def test_command(self):
        args=youtube.command(URL,Path("/private"),1000)
        self.assertIn("--no-playlist",args)
        self.assertIn("bv[height<=1080][ext=mp4]",args)
        self.assertEqual(args[-2:],["--",URL])
        audio=youtube.command(URL,Path("/private"),1000,include_audio=True)
        self.assertIn("bv[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4][acodec!=none]",audio)
        self.assertEqual(audio[audio.index("--merge-output-format")+1],"mp4")
        self.assertNotIn("--cookies-from-browser",args)
        self.assertNotIn("--cookies",args)

    def test_stage_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Store("owner",Path(tmp).resolve())
            def job(key):
                return s.create(JobRequest.model_validate({"request_id":key*32,
                    "input":{"source":URL,"source_kind":"youtube"},"settings":{"kind":"analyzer"}}))["id"]
            def fake(store,url,target,remaining,progress=None,*,include_audio=False):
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
            for key,wanted in [("c",True),("d",False)]:
                req=JobRequest.model_validate({"request_id":key*32,"input":{"source":URL,"source_kind":"youtube"},
                    "settings":{"kind":"extractor","mode":"manual","ranges":[{"start_ms":0,"end_ms":1000}],"include_audio":wanted}})
                child=s.create(req)["id"]
                with patch("app.modules.studio.youtube.download",side_effect=fake) as dl:stage(s,child)
                self.assertEqual(s.get(child)["state"],"ready")
                self.assertEqual(dl.call_args.kwargs["include_audio"],wanted)
            bad=job("b")
            with patch("app.modules.studio.youtube.download",side_effect=RuntimeError("YouTube authentication rejected")):
                stage(s,bad)
            self.assertEqual(s.get(bad)["state"],"failed")
            self.assertTrue(s.get(bad)["message"].startswith("YouTube intake:"))

    def test_verify_audio_selection(self):
        video={"codec_type":"video","height":1080,"width":1920}
        for has_audio in (False,True):
            payload={"streams":[video]+([{"codec_type":"audio"}] if has_audio else []),"format":{"duration":"10"}}
            with patch.object(youtube.subprocess,"run",return_value=MagicMock(stdout=json.dumps(payload))):
                youtube.verify(Path("source.mp4"),include_audio=has_audio)
                with self.assertRaisesRegex(RuntimeError,"audio/video media verification"):
                    youtube.verify(Path("source.mp4"),include_audio=not has_audio)

    def test_private_proxy_routes_and_config(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            store=Store("owner",root)
            proxy=ProxyStore(store)
            profile={"name":"primary","host":"proxy.example","port":8080,"username":"a:b","password":"p@ss"}
            state=proxy.save(Profile.model_validate(profile))
            primary=state["profiles"][0]["id"]
            self.assertNotIn("p@ss",str(state))
            self.assertEqual(youtube.download_routes(store),["http://a%3Ab:p%40ss@proxy.example:8080"])
            state=proxy.save(Profile.model_validate({**profile,"name":"fallback","host":"fallback.example"}))
            fallback=next(p["id"] for p in state["profiles"] if p["name"]=="fallback")
            self.assertEqual(state["active_id"],primary)
            proxy.activate(fallback)
            self.assertEqual(youtube.download_routes(store),["http://a%3Ab:p%40ss@fallback.example:8080"])
            with self.assertRaisesRegex(RuntimeError,"No active YouTube proxy"):
                youtube.download_routes(Store("another",root))
            proxy.activate(primary)
            config=youtube.attempt_config(root,youtube.download_routes(store)[0])
            self.assertEqual(config.stat().st_mode & 0o777,0o600)
            args=youtube.command(URL,root,1000,"tv,web_safari",config)
            self.assertIn("youtube:player_client=tv,web_safari",args)
            self.assertNotIn("p%40ss"," ".join(args))
            self.assertIn("bv[height<=1080][ext=mp4]",args)
            proxy.save(Profile.model_validate({**profile,"id":primary,"password":""}))
            self.assertIn("p%40ss",youtube.download_routes(store)[0])
            self.assertEqual(proxy.delete(primary)["active_id"],fallback)
            proxy.delete(fallback)
            with self.assertRaisesRegex(RuntimeError,"No active YouTube proxy"):
                youtube.download_routes(store)

    def test_proxy_exit_ip(self):
        import httpx
        with tempfile.TemporaryDirectory() as td:
            proxy=ProxyStore(Store("owner",Path(td)))
            state=proxy.save(Profile(name="Test",host="proxy.example",port=8080,username="user",password="secret"))
            pid=state["active_id"]
            client=httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,text="8.8.8.8")))
            with patch("app.modules.studio.proxy.httpx.Client",return_value=client) as factory:
                self.assertEqual(proxy.test(pid),{"ok":True,"exit_ip":"8.8.8.8"})
                self.assertEqual(factory.call_args.kwargs["proxy"],"http://user:secret@proxy.example:8080")
                self.assertFalse(factory.call_args.kwargs["trust_env"])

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
            ([b"Tunnel connection failed: 503"],["default"],"proxy connection failed"),
            ([b"Sign in to confirm",None],["default","tv,web_safari"],None),
            ([b"HTTP Error 429"],["default"],"rate limited"),
        ]
        for errors,expected,final_error in cases:
            with self.subTest(errors=errors),tempfile.TemporaryDirectory() as td:
                root=Path(td)
                store=Store("owner",root)
                target=root/"source.mp4"
                proxy=ProxyStore(store)
                proxy.save(Profile(name="Test",host="proxy.example",port=8080,username="user",password="secret"))
                calls=[]
                def spawn(args,**kwargs):
                    client=args[args.index("--extractor-args")+1].split("=")[1] if "--extractor-args" in args else "default"
                    calls.append(client)
                    for key in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","http_proxy","https_proxy","all_proxy"):
                        self.assertEqual(kwargs["env"][key],"http://user:secret@proxy.example:8080")
                    self.assertEqual(kwargs["env"]["NO_PROXY"],"")
                    self.assertNotIn("--cookies",args)
                    self.assertNotIn("secret"," ".join(args))
                    self.assertIn("--proxy",Path(args[args.index("--config-locations")+1]).read_text())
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
