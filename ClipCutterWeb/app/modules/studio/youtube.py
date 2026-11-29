"""Bounded, video-only YouTube intake using the approved local runtime.
Credentials never cross the API; subprocess output is private and discarded.
"""
import fcntl
import hashlib
import json
import os
import re
import shlex
import urllib.parse
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile
import time

from .contracts import youtube_link
from .store import safe_dir

RUNTIME=Path("/opt/clipcutter-ytdlp/bin")
COOKIE=Path("/var/lib/clipcutter-youtube/cookies.txt")
PROXY_CONFIG=COOKIE.parent/"proxy_profiles.json"
FALLBACK_PROXY_CONFIG=COOKIE.parent/"audio_proxy_profiles.json"
LIMIT=4*1024**3
RESERVE=5_000_000_000
TIMEOUT=3600

def cookie_bytes():
    try:
        with os.fdopen(os.open(COOKIE,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),"rb") as f:
            s=os.fstat(f.fileno())
            if (not stat.S_ISREG(s.st_mode) or s.st_nlink!=1
                    or s.st_uid!=os.geteuid() or stat.S_IMODE(s.st_mode)!=0o600
                    or not 0<s.st_size<=1024*1024):
                raise ValueError()
            data=f.read(1024*1024+1)
            if len(data)>1024*1024 or not data.startswith((b"# Netscape HTTP Cookie File",b"# HTTP Cookie File")):
                raise ValueError()
            return data
    except (OSError,ValueError):
        raise RuntimeError("YouTube cookies missing or unsafe; administrator must install a private Netscape cookie file") from None

def available():
    try:
        cookie_bytes()
        return all(p.is_file() and os.access(p,os.X_OK) for p in
                   (RUNTIME/"yt-dlp",RUNTIME/"deno",Path("/usr/bin/ffprobe")))
    except RuntimeError:
        return False

def selected_proxy(path):
    """Read an administrator-installed, service-private proxy profile snapshot."""
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    except OSError:
        raise RuntimeError("YouTube proxy configuration unavailable") from None
    try:
        with os.fdopen(fd,"rb") as f:
            info=os.fstat(f.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                    or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o600
                    or not 0<info.st_size<=65536):
                raise ValueError()
            cfg=json.loads(f.read(65537))
        if not isinstance(cfg,dict) or type(cfg.get("enabled")) is not bool:
            raise ValueError()
        if not cfg["enabled"]:
            return ""
        profile=next(p for p in cfg["profiles"] if p["id"]==cfg["active_id"])
        host=profile["host"]
        port=profile["port"]
        user=profile["username"]
        password=profile["password"]
        if (not isinstance(host,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*",host)
                or type(port) is not int or not 1<=port<=65535
                or not isinstance(user,str) or not user
                or not isinstance(password,str) or not password):
            raise ValueError()
        quote=lambda value:urllib.parse.quote(value,safe="")
        return f"http://{quote(user)}:{quote(password)}@{host}:{port}"
    except (OSError,ValueError,KeyError,TypeError,StopIteration,AttributeError):
        raise RuntimeError("YouTube proxy configuration invalid or unsafe") from None

def download_routes():
    primary=selected_proxy(PROXY_CONFIG)
    fallback=selected_proxy(FALLBACK_PROXY_CONFIG)
    return [primary,fallback] if fallback and fallback!=primary else [primary]

def failure_kind(error):
    if any(x in error for x in (b"429",b"too many requests")):
        return "rate"
    if any(x in error for x in (b"407",b"proxy authentication")):
        return "proxy_auth"
    if b"403" in error:
        return "denied"
    if any(x in error for x in (b"tunnel connection failed",b"unable to connect to proxy",b"proxyerror")):
        return "transport"
    if any(x in error for x in (b"sign in",b"not a bot",b"cookies are no longer valid",b"login")):
        return "auth"
    if any(x in error for x in (b"this video is unavailable",b"video unavailable")):
        return "unavailable"
    return "other"

ERROR_MESSAGES={
    "rate":"YouTube rate limited this route; retry later",
    "proxy_auth":"YouTube proxy authentication rejected",
    "denied":"YouTube access denied; check source permissions",
    "transport":"YouTube proxy connection failed",
    "auth":"YouTube authentication rejected; refresh VPS cookies and retry",
    "unavailable":"YouTube video unavailable; check source permissions",
    "other":"YouTube download failed or requested video-only format unavailable",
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

def command(url, work, limit, client="default", config=None):
    extra=[] if config is None else ["--config-locations",str(config)]
    if client!="default":extra += ["--extractor-args","youtube:player_client="+client]
    return [str(RUNTIME/"yt-dlp"),"--ignore-config"]+extra+["--no-playlist",
            "--no-cache-dir","--no-progress","--no-warnings","--no-mtime",
            "--no-remote-components","--no-plugin-dirs",
            "--cookies",str(work/"cookies.txt"),
            "--js-runtimes","deno:"+str(RUNTIME/"deno"),
            "--ffmpeg-location","/usr/bin","--socket-timeout","30",
            "--retries","2","--fragment-retries","2","--max-filesize",str(limit),
            "--match-filter","!is_live",
            "-f","bv[height<=1080][ext=mp4]",
            "-o",str(work/"source.%(ext)s"),"--",youtube_link(url)]

def stop(proc):
    if proc.poll() is None:
        try: os.killpg(proc.pid,signal.SIGKILL)
        except ProcessLookupError: pass
        proc.wait()

def verify(path):
    try:
        p=subprocess.run(["/usr/bin/ffprobe","-v","error","-show_entries",
                          "stream=codec_type,height,width:format=duration","-of","json",str(path)],
                         capture_output=True,timeout=60,check=True)
        data=json.loads(p.stdout)
        streams=data["streams"]
        video=[s for s in streams if s.get("codec_type")=="video"]
        duration=float(data["format"]["duration"])
        if (len(video)!=1 or any(s.get("codec_type")=="audio" for s in streams)
                or not 0<video[0]["height"]<=1080 or not 0<video[0]["width"]
                or not 0<duration<=86400):
            raise ValueError()
    except (ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError):
        raise RuntimeError("YouTube file failed video-only media verification") from None

def download(store,url,target,remaining,progress=None):
    if not available():
        raise RuntimeError("YouTube runtime or private cookies not configured")
    url=youtube_link(url)
    # One transfer per deployment; no shared mutable cookie jar.
    locks=safe_dir(store.root.parent.parent/"youtube-locks")
    with os.fdopen(os.open(locks/"download.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another YouTube download is active; retry intake") from None
        limit=min(LIMIT,remaining,shutil.disk_usage(target.parent).free-RESERVE)
        if limit<=0:
            raise RuntimeError("Insufficient VPS storage reserve")
        routes=download_routes()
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
                with (work/"cookies.txt").open("xb") as f:
                    os.chmod(work/"cookies.txt",0o600)
                    f.write(cookie_bytes())
                config=attempt_config(work,proxy)
                # Private HOME and cache; no ambient config or credentials.
                env={"PATH":str(RUNTIME)+":/usr/bin:/bin","HOME":td,
                     "XDG_CONFIG_HOME":td,"XDG_CACHE_HOME":td,"LANG":"C.UTF-8"}
                with (work/"error.log").open("w+b") as log:
                    proc=subprocess.Popen(command(url,work,limit,client,config),stdin=subprocess.DEVNULL,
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
                media=work/"source.mp4"
                if media.is_symlink() or not media.is_file() or not 0<media.stat().st_size<=limit:
                    raise RuntimeError("YouTube did not return one valid MP4")
                verify(media)
                sha,md5=hashlib.sha256(),hashlib.md5(usedforsecurity=False)
                with media.open("rb") as f:
                    for chunk in iter(lambda:f.read(1024*1024),b""):
                        sha.update(chunk);md5.update(chunk)
                size=media.stat().st_size
                with media.open("rb") as f:os.fsync(f.fileno())
                media.rename(target)
                return {"name":"source.mp4","size":size,"sha256":sha.hexdigest(),"md5":md5.hexdigest()}
        raise RuntimeError(ERROR_MESSAGES[last_kind])
