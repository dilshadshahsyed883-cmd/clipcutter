"""Bounded YouTube intake using the approved local runtime.
Credentials never cross the API; subprocess output is private and discarded.
"""
import fcntl
import hashlib
import json
import os
import shlex
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

from .contracts import youtube_link
from .store import safe_dir
from .proxy import ProxyStore

RUNTIME=Path("/opt/clipcutter-ytdlp/bin")
LIMIT=4*1024**3
RESERVE=5_000_000_000
TIMEOUT=3600

def available():
    return all(p.is_file() and os.access(p,os.X_OK) for p in
               (RUNTIME/"yt-dlp",RUNTIME/"deno",Path("/usr/bin/ffprobe"),Path("/usr/bin/ffmpeg")))

def download_routes(store):
    return ProxyStore(store).routes()

def failure_kind(error):
    if any(x in error for x in (b"429",b"too many requests")):
        return "rate"
    if any(x in error for x in (b"407",b"proxy authentication")):
        return "proxy_auth"
    if b"403" in error:
        return "denied"
    if any(x in error for x in (b"tunnel connection failed",b"unable to connect to proxy",b"proxyerror")):
        return "transport"
    if any(x in error for x in (b"sign in",b"not a bot",b"login")):
        return "auth"
    if any(x in error for x in (b"this video is unavailable",b"video unavailable")):
        return "unavailable"
    return "other"

ERROR_MESSAGES={
    "rate":"YouTube rate limited this route; retry later",
    "proxy_auth":"YouTube proxy authentication rejected",
    "denied":"YouTube access denied; check source permissions",
    "transport":"YouTube proxy connection failed",
    "auth":"YouTube authentication required; this video cannot be downloaded without account access",
    "unavailable":"YouTube video unavailable; check source permissions",
    "other":"YouTube download failed or requested media format unavailable",
}

def playback_attempts(routes):
    for index,proxy in enumerate(routes):
        yield index,proxy,"default"
        yield index,proxy,"tv,web_safari"

def attempt_config(work,proxy):
    config=work/"yt-dlp.conf"
    fd=os.open(config,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w") as f:
        f.write("--proxy "+shlex.quote(proxy)+"\n")
    return config

def command(url, work, limit, client="default", config=None, include_audio=False, audio_only=False):
    extra=[] if config is None else ["--config-locations",str(config)]
    if client!="default":extra += ["--extractor-args","youtube:player_client="+client]
    common=[str(RUNTIME/"yt-dlp"),"--ignore-config"]+extra+["--no-playlist",
            "--no-cache-dir","--no-progress","--no-warnings","--no-mtime",
            "--no-remote-components","--no-plugin-dirs",
            "--js-runtimes","deno:"+str(RUNTIME/"deno"),
            "--ffmpeg-location","/usr/bin","--socket-timeout","30",
            "--retries","2","--fragment-retries","2","--max-filesize",str(limit),
            "--match-filter","!is_live"]
    if audio_only:
        return common+["-f","ba","-x","--audio-format","mp3","--audio-quality","5",
                       "-o",str(work/"source.%(ext)s"),"--",youtube_link(url)]
    video="bv[height<=1080][ext=mp4]"
    fmt=video+"+ba[ext=m4a]/b[height<=1080][ext=mp4][acodec!=none]" if include_audio else video
    return common+["-f",fmt,"--merge-output-format","mp4",
                   "-o",str(work/"source.%(ext)s"),"--",youtube_link(url)]

def stop(proc):
    if proc.poll() is None:
        try: os.killpg(proc.pid,signal.SIGKILL)
        except ProcessLookupError: pass
        proc.wait()

def verify(path,include_audio=False,audio_only=False):
    try:
        p=subprocess.run(["/usr/bin/ffprobe","-v","error","-show_entries",
                          "stream=codec_type,height,width:format=duration","-of","json",str(path)],
                         capture_output=True,timeout=60,check=True)
        data=json.loads(p.stdout)
        streams=data["streams"]
        video=[s for s in streams if s.get("codec_type")=="video"]
        duration=float(data["format"]["duration"])
        audio=[s for s in streams if s.get("codec_type")=="audio"]
        if audio_only:
            valid=(len(video)==0 and len(audio)==1 and 0<duration<=86400)
        else:
            valid=(len(video)==1 and len(audio)==(1 if include_audio else 0)
                   and 0<video[0]["height"]<=1080 and 0<video[0]["width"]
                   and 0<duration<=86400)
        if not valid:
            raise ValueError()
    except (ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError):
        raise RuntimeError("YouTube file failed requested audio/video media verification") from None

def download(store,url,target,remaining,progress=None,*,include_audio=False,audio_only=False,wait_for_lock=False):
    if not available():
        raise RuntimeError("YouTube runtime not configured")
    url=youtube_link(url)
    # One transfer per deployment.
    locks=safe_dir(store.root.parent.parent/"youtube-locks")
    with os.fdopen(os.open(locks/"download.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as lock:
        lock_deadline=time.monotonic()+TIMEOUT
        while True:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait_for_lock:
                    raise RuntimeError("Another YouTube download is active; retry intake") from None
                if time.monotonic()>=lock_deadline:
                    raise RuntimeError("Timed out waiting for the active YouTube download") from None
                time.sleep(2)
        limit=min(LIMIT,remaining,shutil.disk_usage(target.parent).free-RESERVE)
        if limit<=0:
            raise RuntimeError("Insufficient VPS storage reserve")
        routes=download_routes(store)
        deadline=time.monotonic()+TIMEOUT
        skip_route=-1
        last_kind="other"
        for route_index,proxy,client in playback_attempts(routes):
            if route_index==skip_route:
                continue
            if time.monotonic()>=deadline:
                raise RuntimeError("YouTube download timed out; retry intake")
            with tempfile.TemporaryDirectory(prefix="youtube-",dir=target.parent) as td:
                work=Path(td)
                config=attempt_config(work,proxy)
                # Private HOME and cache; explicitly route all subprocess HTTP traffic.
                env={"PATH":str(RUNTIME)+":/usr/bin:/bin","HOME":td,
                     "XDG_CONFIG_HOME":td,"XDG_CACHE_HOME":td,"LANG":"C.UTF-8",
                     **{k:proxy for k in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","http_proxy","https_proxy","all_proxy")},
                     "NO_PROXY":"","no_proxy":""}
                with (work/"error.log").open("w+b") as log:
                    proc=subprocess.Popen(command(url,work,limit,client,config,include_audio=include_audio,audio_only=audio_only),stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL,stderr=log,env=env,
                                          start_new_session=True)
                    last_progress=0.0
                    try:
                        while proc.poll() is None:
                            used=sum(p.stat().st_size for p in work.iterdir() if p.is_file() and not p.is_symlink())
                            now=time.monotonic()
                            if progress is not None and now-last_progress>=2:
                                received=sum(p.stat().st_size for p in work.glob("source.*") if p.is_file() and not p.is_symlink() and not p.name.endswith(".ytdl"))
                                progress(received);last_progress=now
                            if used>limit+2*1024**2 or shutil.disk_usage(work).free<RESERVE:
                                raise RuntimeError("YouTube download exceeded VPS storage limit")
                            if time.monotonic()>=deadline:
                                raise RuntimeError("YouTube download timed out; retry intake")
                            time.sleep(.5)
                    finally:
                        stop(proc)
                    if proc.returncode:
                        log.seek(max(0,log.tell()-65536))
                        error=log.read(65536).lower()
                        kind=failure_kind(error)
                        last_kind=kind
                        if kind=="transport" and route_index+1<len(routes):
                            skip_route=route_index
                            continue
                        if kind in ("auth","unavailable"):
                            continue
                        raise RuntimeError(ERROR_MESSAGES[kind])
                media=work/("source.mp3" if audio_only else "source.mp4")
                if media.is_symlink() or not media.is_file() or not 0<media.stat().st_size<=limit:
                    raise RuntimeError("YouTube did not return one valid audio/video file")
                verify(media,include_audio=include_audio,audio_only=audio_only)
                sha,md5=hashlib.sha256(),hashlib.md5(usedforsecurity=False)
                with media.open("rb") as f:
                    for chunk in iter(lambda:f.read(1024*1024),b""):
                        sha.update(chunk);md5.update(chunk)
                size=media.stat().st_size
                with media.open("rb") as f:os.fsync(f.fileno())
                media.rename(target)
                return {"name":media.name,"size":size,"sha256":sha.hexdigest(),"md5":md5.hexdigest()}
        raise RuntimeError(ERROR_MESSAGES[last_kind])
