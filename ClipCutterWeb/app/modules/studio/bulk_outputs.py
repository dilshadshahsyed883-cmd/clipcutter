"""Owner-scoped bulk clip downloads and durable, explicitly confirmed output deletion."""
from contextlib import contextmanager
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Literal
from uuid import uuid4
import zipfile
from fastapi import HTTPException
from pydantic import Field
from .contracts import Strict
from .store import safe_dir
from .intake import RESERVE
from .output_names import init
from .completed_cleanup import ID,remove_dir

log=logging.getLogger(__name__)

class PrepareZip(Strict):
    layout: Literal["single","separate"]="single"

class DeleteAll(Strict):
    confirmation: Literal["delete_all"]
    snapshot: str=Field(pattern=r"^[a-f0-9]{64}$")

@contextmanager
def archive_lock(s):
    root=safe_dir(s.root/"orchestration-locks")
    with os.fdopen(os.open(root/"bulk-outputs.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        yield

def completed(c,s):
    table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone()
    if not table:return []
    return c.execute("""SELECT r.id,a.attempt_id,a.phase,g.action
        FROM requests r LEFT JOIN gpu_attempts a ON a.job_id=r.id
        LEFT JOIN gpu_commands g ON g.job_id=r.id
        WHERE r.owner=? AND r.kind='extractor' AND r.state='completed' ORDER BY r.id""",(s.owner,)).fetchall()

def deletable(rows):
    return [r for r in rows if r["phase"]=="acknowledged" and not r["action"] and ID.fullmatch(r["attempt_id"] or "")]

def snapshot(rows):
    return hashlib.sha256("\n".join(r["id"]+":"+r["attempt_id"] for r in rows).encode()).hexdigest()

def clip_rows(c,s):
    return c.execute("""SELECT r.id AS jid,o.name AS original,o.size,o.sha256,
        COALESCE(a.display,o.name) AS display,COALESCE(n.name,i.label,'Job') AS label
        FROM requests r JOIN outputs o ON o.job_id=r.id
        LEFT JOIN output_names a ON a.job_id=o.job_id AND a.original=o.name
        LEFT JOIN request_batch_names n ON n.job_id=r.id
        LEFT JOIN request_identities i ON i.job_id=r.id
        WHERE r.owner=? AND r.kind='extractor' AND r.state='completed'
        AND o.media_type='video/mp4' AND COALESCE(a.deleted,0)=0
        ORDER BY r.created_at,r.id,o.name""",(s.owner,)).fetchall()

def summary(s):
    init(s)
    with s.connect() as c:
        rows=completed(c,s);eligible=deletable(rows);clips=clip_rows(c,s)
        return {"jobs":len(rows),"clips":len(clips),"bytes":sum(r["size"] for r in clips),
                "delete_jobs":len(eligible),"held_jobs":len(rows)-len(eligible),"snapshot":snapshot(eligible)}

def unique_name(name,used):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",name):raise HTTPException(409,"Unsafe clip filename")
    stem,suffix=os.path.splitext(name);candidate=name;n=1
    while candidate.casefold() in used:
        n+=1;candidate=f"{stem}_{n}{suffix}"
    used.add(candidate.casefold())
    return candidate

def make_all_zip(s,layout):
    if layout not in ("single","separate"):raise HTTPException(422,"Invalid ZIP layout")
    init(s)
    with archive_lock(s):
        with s.connect() as c:rows=clip_rows(c,s)
        if not rows:raise HTTPException(404,"No completed clips available")
        root=safe_dir(s.root/"output-zips")
        total=sum(r["size"] for r in rows)
        if shutil.disk_usage(root).free-RESERVE<total+max(1024**2,len(rows)*1024):
            raise HTTPException(507,"Insufficient VPS space for the complete ZIP")
        fd,raw=tempfile.mkstemp(suffix=".zip",dir=root);os.close(fd);p=Path(raw)
        used={}
        try:
            with zipfile.ZipFile(p,"w",compression=zipfile.ZIP_STORED,allowZip64=True) as z:
                for row in rows:
                    jid=row["jid"]
                    if not ID.fullmatch(jid):raise HTTPException(409,"Invalid completed job")
                    name=row["original"]
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",name):raise HTTPException(409,"Unsafe clip path")
                    path=s.root/"outputs"/jid/name
                    if path.resolve()!=path or not path.is_file() or path.stat().st_nlink!=1 or path.stat().st_size!=row["size"]:
                        raise HTTPException(409,"Verified clip unavailable; ZIP not created")
                    folder=""
                    if layout=="separate":
                        label=re.sub(r"[^A-Za-z0-9_-]+","_",row["label"]).strip("_")[:60] or "Job"
                        folder=label+"-"+jid+"/"
                    archive_name=folder+unique_name(row["display"],used.setdefault(folder,set()))
                    with path.open("rb") as src,z.open(archive_name,"w",force_zip64=True) as dest:
                        digest=hashlib.sha256();size=0
                        for chunk in iter(lambda:src.read(1024*1024),b""):
                            dest.write(chunk);digest.update(chunk);size+=len(chunk)
                        if size!=row["size"] or digest.hexdigest()!=row["sha256"]:
                            raise HTTPException(409,"Verified clip changed; ZIP not created")
            return p
        except Exception:
            p.unlink(missing_ok=True);raise

def prepare_zip(s,layout):
    root=safe_dir(s.root/"output-zips")
    # Reclaim abandoned prepared downloads after a day, not active transfers.
    for p in root.glob("prepared-*.zip"):
        if re.fullmatch(r"prepared-[a-f0-9]{32}-(single|separate)\.zip",p.name) and not p.is_symlink() and p.is_file() and time.time()-p.stat().st_mtime>86400:
            p.unlink(missing_ok=True)
    path=make_all_zip(s,layout)
    token=uuid4().hex+"-"+layout
    try:os.replace(path,root/("prepared-"+token+".zip"))
    except Exception:path.unlink(missing_ok=True);raise
    return {"token":token}

def take_prepared(s,token):
    if not re.fullmatch(r"[a-f0-9]{32}-(single|separate)",token):raise HTTPException(404,"ZIP not available")
    root=safe_dir(s.root/"output-zips");path=root/("prepared-"+token+".zip")
    if path.resolve()!=path or not path.is_file() or path.stat().st_nlink!=1:
        raise HTTPException(404,"ZIP not available")
    # Atomic one-time claim prevents duplicate downloads of a prepared archive.
    claimed=root/("transfer-"+uuid4().hex+".zip")
    try:os.rename(path,claimed)
    except FileNotFoundError:raise HTTPException(404,"ZIP already downloaded") from None
    return claimed,token.rsplit("-",1)[1]

def delete_all(s,data):
    with s.admission(),s.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        rows=completed(c,s);eligible=deletable(rows)
        if snapshot(eligible)!=data.snapshot:raise HTTPException(409,"Completed outputs changed. Reopen confirmation.")
        if not eligible:raise HTTPException(409,"No acknowledged completed jobs to delete")
        now=int(time.time())
        for row in eligible:
            jid=row["id"]
            c.execute("INSERT INTO completed_output_delete(job_id,attempt_id) VALUES(?,?)",(jid,row["attempt_id"]))
            c.execute("UPDATE requests SET state='deleted',message='Completed output deletion queued',updated_at=? WHERE id=? AND owner=? AND state='completed'",(now,jid,s.owner))
        return {"deleted_ids":[r["id"] for r in eligible],"held_jobs":len(rows)-len(eligible),"storage_cleanup_queued":True}

def pending_delete(s):
    with s.connect() as c:
        row=c.execute("""SELECT d.job_id FROM completed_output_delete d JOIN requests r ON r.id=d.job_id
            WHERE r.owner=? AND r.kind='extractor' AND r.state='deleted' AND d.purged_at IS NULL AND d.retry_after<=?
            ORDER BY d.rowid LIMIT 1""",(s.owner,int(time.time()))).fetchone()
        return row[0] if row else None

def purge_deleted(s,jid):
    if not ID.fullmatch(jid):raise ValueError("Invalid deletion job")
    locks=safe_dir(s.root/"dispatch-locks")
    with os.fdopen(os.open(locks/(jid+".lock"),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return False
        with s.connect() as c:
            r=c.execute("""SELECT r.request_id,d.attempt_id FROM completed_output_delete d
                JOIN requests r ON r.id=d.job_id JOIN gpu_attempts a ON a.job_id=r.id AND a.attempt_id=d.attempt_id
                WHERE r.id=? AND r.owner=? AND r.kind='extractor' AND r.state='deleted'
                AND a.phase='acknowledged' AND d.purged_at IS NULL AND d.retry_after<=?
                AND NOT EXISTS(SELECT 1 FROM gpu_commands g WHERE g.job_id=r.id)""",(jid,s.owner,int(time.time()))).fetchone()
            if not r:return False
            if not ID.fullmatch(r["request_id"]) or not ID.fullmatch(r["attempt_id"]):raise RuntimeError("Invalid deletion identity")
            attempts={r["attempt_id"]}
            attempts.update(x[0] for x in c.execute("SELECT attempt_id FROM gpu_performance WHERE job_id=? AND action='vps_export'",(jid,)) if ID.fullmatch(x[0]))
        try:
            with archive_lock(s):
                for folder,key in (("outputs",jid),("inputs",jid),("inputs",jid+".partial"),("delivery-parts",jid),("reference-uploads",r["request_id"])):
                    remove_dir(s.root,s.root/folder/key)
                for attempt in attempts:remove_dir(s.root,s.root/"vps-export"/attempt)
            with s.connect() as c:
                c.execute("UPDATE completed_output_delete SET purged_at=?,retry_after=0 WHERE job_id=?",(int(time.time()),jid))
            return True
        except Exception:
            log.exception("Completed output storage cleanup deferred for job %s",jid)
            with s.connect() as c:
                c.execute("UPDATE completed_output_delete SET retry_after=? WHERE job_id=?",(int(time.time())+60,jid))
            return False
