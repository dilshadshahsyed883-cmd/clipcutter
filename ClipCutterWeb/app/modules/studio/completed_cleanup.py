"""Owner-local, restart-safe cleanup after successful clip export acknowledgement."""
import fcntl
import hashlib
import logging
import os
import re
import shutil
import time
from .store import safe_dir

log=logging.getLogger(__name__)
ID=re.compile(r"[a-f0-9]{32}")

def pending(store):
    """Return a single due job, including previously completed exports."""
    with store.connect() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone():
            return None
        row=c.execute("""SELECT r.id FROM requests r JOIN gpu_attempts a ON a.job_id=r.id
            LEFT JOIN completed_input_cleanup d ON d.job_id=r.id AND d.attempt_id=a.attempt_id
            WHERE r.owner=? AND r.kind='extractor' AND r.state='completed' AND a.phase='acknowledged'
            AND NOT EXISTS (SELECT 1 FROM gpu_commands g WHERE g.job_id=r.id)
            AND EXISTS (SELECT 1 FROM outputs o WHERE o.job_id=r.id AND o.media_type='video/mp4')
            AND d.cleaned_at IS NULL AND COALESCE(d.retry_after,0)<=?
            ORDER BY r.updated_at,r.id LIMIT 1""",(store.owner,int(time.time()))).fetchone()
        return row[0] if row else None

def remove_dir(root,path):
    # Never follow a link or remove a shared/outside directory.
    if not path.exists() and not path.is_symlink():return
    if path.parent.parent!=root or path.resolve()!=path:
        raise RuntimeError("Unsafe completed-job cleanup path")
    safe_dir(path.parent);safe_dir(path)
    shutil.rmtree(path)
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)

def cleanup(store,jid):
    if not ID.fullmatch(jid):raise ValueError("Invalid cleanup job ID")
    locks=safe_dir(store.root/"dispatch-locks")
    with os.fdopen(os.open(locks/(jid+".lock"),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return False
        with store.connect() as c:
            job=store.row(c,jid)
            a=c.execute("SELECT attempt_id,phase FROM gpu_attempts WHERE job_id=?",(jid,)).fetchone()
            if job["kind"]!="extractor" or job["state"]!="completed" or not a or a["phase"]!="acknowledged":
                return False
            if c.execute("SELECT 1 FROM gpu_commands WHERE job_id=?",(jid,)).fetchone():return False
            attempt=a["attempt_id"]
            if not ID.fullmatch(attempt) or not ID.fullmatch(job["request_id"]):raise RuntimeError("Invalid cleanup identity")
            prior=c.execute("SELECT cleaned_at,retry_after FROM completed_input_cleanup WHERE job_id=? AND attempt_id=?",(jid,attempt)).fetchone()
            if prior and (prior["cleaned_at"] is not None or prior["retry_after"]>int(time.time())):return False
            outputs=store.output_list(jid)
            if not any(x["media_type"]=="video/mp4" for x in outputs):return False
            vps_attempts={attempt}
            vps_attempts.update(r[0] for r in c.execute("SELECT attempt_id FROM gpu_performance WHERE job_id=? AND action='vps_export'",(jid,)) if ID.fullmatch(r[0]))
            request_key=job["request_id"]
        try:
            # Recheck the durable output receipt and media bytes before removing
            # any input. Never delete output media, scan history or shared images.
            for item in outputs:
                path,_=store.output_path(jid,item["name"])
                digest=hashlib.sha256()
                with path.open("rb") as f:
                    for chunk in iter(lambda:f.read(1024*1024),b""):digest.update(chunk)
                if digest.hexdigest()!=item["sha256"]:raise RuntimeError("Published output digest changed")
            with store.admission(),store.connect() as c:
                current=store.row(c,jid)
                latest=c.execute("SELECT attempt_id,phase FROM gpu_attempts WHERE job_id=?",(jid,)).fetchone()
                if current["state"]!="completed" or not latest or tuple(latest)!=(attempt,"acknowledged"):
                    return False
                if c.execute("SELECT 1 FROM gpu_commands WHERE job_id=?",(jid,)).fetchone():return False
            # Completed jobs cannot re-enter processing. Work outside the global
            # admission lock so active transfers and new requests are not blocked.
            for folder,key in (("inputs",jid),("inputs",jid+".partial"),("delivery-parts",jid),("reference-uploads",request_key)):
                remove_dir(store.root,store.root/folder/key)
            for key in vps_attempts:remove_dir(store.root,store.root/"vps-export"/key)
        except Exception:
            log.exception("Completed clip cleanup deferred for job %s",jid)
            with store.connect() as c:
                c.execute("""INSERT INTO completed_input_cleanup(job_id,attempt_id,cleaned_at,retry_after)
                    VALUES(?,?,NULL,?) ON CONFLICT(job_id) DO UPDATE SET attempt_id=excluded.attempt_id,cleaned_at=NULL,retry_after=excluded.retry_after""",
                    (jid,attempt,int(time.time())+60))
            return False
        with store.connect() as c:
            c.execute("""INSERT INTO completed_input_cleanup(job_id,attempt_id,cleaned_at,retry_after)
                VALUES(?,?,?,0) ON CONFLICT(job_id) DO UPDATE SET attempt_id=excluded.attempt_id,cleaned_at=excluded.cleaned_at,retry_after=0""",
                (jid,attempt,int(time.time())))
        return True
