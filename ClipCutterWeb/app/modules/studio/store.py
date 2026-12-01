"""Owner-scoped persistent request ledger. No scheduler and no browser worker callback."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4
from fastapi import HTTPException
from .contracts import JobRequest

KINDS={"extractor","analyzer"}
TRANSITIONS={"awaiting_input":{"staging","failed"},"failed":{"staging","awaiting_input"},"staging":{"ready","failed","cancelled"},"ready":{"processing","cancelled","failed"},"processing":{"delivering","review","failed","cancelled"},"delivering":{"failed"}}

def safe_dir(path):
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    st=path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)!=0o700 or path.resolve()!=path:
        raise HTTPException(503,"Unsafe studio storage")
    return path

class Store:
    def __init__(self,owner,root=None):
        self.owner=owner.casefold()
        base=Path(root or os.environ.get("CLIPCUTTER_WEB_DATA_ROOT",""))
        if not base.is_absolute() or not base.is_dir() or base.resolve()!=base:
            raise HTTPException(503,"Studio storage not configured")
        self.root=safe_dir(safe_dir(base/"studio")/hashlib.sha256(self.owner.encode()).hexdigest())
        self.db=self.root/"requests.sqlite3"
        try:
            fd=os.open(self.db,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
            os.close(fd)
        except FileExistsError:
            pass
        st=self.db.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)!=0o600:
            raise HTTPException(503,"Unsafe studio database")
        with self.connect() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS requests(
                id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, owner TEXT NOT NULL,
                kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                progress REAL, message TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS request_batch_names(job_id TEXT PRIMARY KEY REFERENCES requests(id),name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS request_identities(job_id TEXT PRIMARY KEY REFERENCES requests(id),identity_id TEXT NOT NULL,label TEXT NOT NULL,slug TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS gpu_commands(job_id TEXT PRIMARY KEY REFERENCES requests(id), action TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS gpu_attempt_history(attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, phase TEXT NOT NULL, recorded_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS gpu_performance(attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                action TEXT NOT NULL, state TEXT NOT NULL, timing TEXT NOT NULL, observed_at INTEGER NOT NULL,
                parallel_limit INTEGER);
            CREATE TABLE IF NOT EXISTS completed_output_delete(
                job_id TEXT PRIMARY KEY REFERENCES requests(id),attempt_id TEXT NOT NULL,
                purged_at INTEGER,retry_after INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS completed_input_cleanup(
                job_id TEXT PRIMARY KEY REFERENCES requests(id),attempt_id TEXT NOT NULL,
                cleaned_at INTEGER,retry_after INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS outputs(
                job_id TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL,
                sha256 TEXT NOT NULL, media_type TEXT NOT NULL,
                PRIMARY KEY(job_id,name), FOREIGN KEY(job_id) REFERENCES requests(id));
            """)

    @contextmanager
    def connect(self):
        c=sqlite3.connect(self.db,timeout=10)
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            with c: yield c
        finally: c.close()

    @contextmanager
    def admission(self):
        locks=safe_dir(self.root/"orchestration-locks")
        with os.fdopen(os.open(locks/"admission.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            yield

    def create(self,req:JobRequest):
        with self.admission():return self._create(req)

    def _create(self,req:JobRequest,identity=None):
        payload=json.dumps(req.model_dump(exclude={"request_id"}),sort_keys=True,separators=(",",":"))
        now=int(time.time())
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT * FROM requests WHERE request_id=? AND owner=?",(req.request_id,self.owner)).fetchone()
            if row:
                old=json.loads(row["payload"]); new=json.loads(payload)
                old["settings"].setdefault("reference_uploads",[])
                if old["settings"].get("kind")=="extractor":old["settings"].setdefault("auto_approve_export",False)
                if new["input"]["source_kind"]=="auto" and old["input"]["source_kind"] in ("video","zip"):
                    old["input"]["source_kind"]="auto"
                prior=c.execute("SELECT identity_id,label,slug FROM request_identities WHERE job_id=?",(row["id"],)).fetchone()
                if old!=new or (tuple(prior) if prior else None)!=identity: raise HTTPException(409,"Request ID already used with different settings")
                return self.public(row)
            count=c.execute("SELECT count(*) FROM requests WHERE owner=? AND state='awaiting_input'",(self.owner,)).fetchone()[0]
            if count>=500: raise HTTPException(409,"Pending request limit reached")
            jid=uuid4().hex
            c.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?)",
                (jid,req.request_id,self.owner,req.settings.kind,payload,"awaiting_input",now,now,None,"Queued for automatic input download"))
            if identity:c.execute("INSERT INTO request_identities VALUES(?,?,?,?)",(jid,*identity))
            return self.public(c.execute("SELECT * FROM requests WHERE id=?",(jid,)).fetchone())

    def public(self,row):
        return {"id":row["id"],"kind":row["kind"],"state":row["state"],"progress":row["progress"],
                "message":row["message"],"created_at":row["created_at"],"updated_at":row["updated_at"],
                **json.loads(row["payload"])}

    def list(self,kind):
        with self.connect() as c:
            rows=c.execute("SELECT * FROM requests WHERE owner=? AND kind=? AND state!='deleted' ORDER BY created_at DESC,id DESC LIMIT 200",(self.owner,kind)).fetchall()
            result=[self.public(r) for r in rows]
            table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone()
            for item in result:
                a=c.execute("SELECT phase FROM gpu_attempts WHERE job_id=?",(item["id"],)).fetchone() if table else None
                cmd=c.execute("SELECT action FROM gpu_commands WHERE job_id=?",(item["id"],)).fetchone()
                item["gpu_phase"]=a["phase"] if a else None
                item["gpu_command"]=cmd["action"] if cmd else None
                item["gpu_cancel_allowed"]=self.gpu_cancel_allowed(item,a["phase"] if a else None)
            return result

    def row(self,c,jid):
        if not re.fullmatch(r"[a-f0-9]{32}",jid): raise HTTPException(404,"Request not found")
        row=c.execute("SELECT * FROM requests WHERE id=? AND owner=?",(jid,self.owner)).fetchone()
        if not row: raise HTTPException(404,"Request not found")
        return row

    def get(self,jid):
        with self.connect() as c: return self.public(self.row(c,jid))

    def rename_batch(self,jid,name):
        if not isinstance(name,str) or len(name)>120 or any(ord(ch)<32 or ord(ch)==127 for ch in name):
            raise HTTPException(422,"Invalid batch name")
        name=name.strip()
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=self.row(c,jid)
            if row["state"]=="deleted" or row["kind"]!="extractor":
                raise HTTPException(404,"Batch not found")
            if name:
                c.execute("INSERT INTO request_batch_names VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET name=excluded.name",(jid,name))
            else:
                c.execute("DELETE FROM request_batch_names WHERE job_id=?",(jid,))
        return {"id":jid,"batch_name":name or None}

    def request_key(self,jid):
        with self.connect() as c: return self.row(c,jid)["request_id"]

    def resolve_source(self,jid,kind):
        if kind not in ("video","zip"): raise ValueError("Invalid detected source")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=self.row(c,jid); payload=json.loads(row["payload"])
            if row["state"]!="staging" or payload["input"]["source_kind"]!="auto": raise RuntimeError("Stale source detection")
            payload["input"]["source_kind"]=kind
            c.execute("UPDATE requests SET payload=? WHERE id=? AND owner=?",(json.dumps(payload,sort_keys=True,separators=(",",":")),jid,self.owner))

    def delete_request(self,jid):
        """Tombstone inactive requests; never abandon an unresolved GPU attempt."""
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=self.row(c,jid)
            if row["state"]=="deleted":return self.public(row)
            if row["state"] not in ("awaiting_input","ready","failed","cancelled","completed"):
                raise HTTPException(409,"Active or batch parent requests cannot be deleted")
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone():
                attempt=c.execute("SELECT phase FROM gpu_attempts WHERE job_id=?",(jid,)).fetchone()
                if attempt and attempt["phase"] not in ("acknowledged","failed_clean","cancelled_clean","vps_failed","vps_cancelled"):
                    raise HTTPException(409,"GPU attempt must be reconciled before deletion")
            if c.execute("SELECT 1 FROM gpu_commands WHERE job_id=?",(jid,)).fetchone():raise HTTPException(409,"GPU action pending")
            c.execute("UPDATE requests SET state='deleted',message='Deleted by owner',updated_at=? WHERE id=? AND owner=?",(int(time.time()),jid,self.owner))
            return self.public(self.row(c,jid))

    def cancel(self,jid):
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=self.row(c,jid)
            if row["state"]=="cancelled": return self.public(row)
            if row["state"]!="awaiting_input": raise HTTPException(409,"Request cannot be cancelled by this control")
            c.execute("UPDATE requests SET state='cancelled',message='Cancelled before input intake',updated_at=? WHERE id=? AND owner=?",(int(time.time()),jid,self.owner))
            return self.public(self.row(c,jid))

    @staticmethod
    def gpu_cancel_allowed(row,phase):
        if phase=="vps_processing":return row["state"]=="processing"
        if row["state"]!="ready":return False
        if phase not in (None,"new","create_intent","staging","vps_new"):return False
        return not (phase=="staging" and row["progress"]==100 and row["message"].startswith("GPU uploading:"))

    def _cancel_before_dispatch(self,c,jid,attempt):
        if attempt:
            phase="vps_cancelled" if attempt["phase"]=="vps_new" else "cancelled_clean"
            c.execute("INSERT OR IGNORE INTO gpu_attempt_history VALUES (?,?,?,?)",(attempt["attempt_id"],jid,"cancelled",int(time.time())))
            c.execute("UPDATE gpu_attempts SET phase=? WHERE job_id=? AND attempt_id=?",(phase,jid,attempt["attempt_id"]))
        c.execute("UPDATE requests SET state='cancelled',message='Cancelled before dispatch; verified inputs retained',updated_at=? WHERE id=? AND owner=?",(int(time.time()),jid,self.owner))
        c.execute("DELETE FROM gpu_commands WHERE job_id=? AND action='cancel'",(jid,))

    def finalize_queued_cancellations(self):
        """Resolve old pending local cancellations without worker access."""
        with self.admission(),self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone():return
            rows=c.execute("""SELECT r.id,r.state,r.progress,r.message,a.attempt_id,a.phase FROM requests r
                JOIN gpu_commands g ON g.job_id=r.id AND g.action='cancel'
                LEFT JOIN gpu_attempts a ON a.job_id=r.id
                WHERE r.owner=? AND r.state='ready' AND (a.phase IS NULL OR a.phase IN ('new','vps_new','create_intent','staging'))""",(self.owner,)).fetchall()
            for row in rows:
                phase=row["phase"]
                if phase in (None,"new","vps_new"):
                    self._cancel_before_dispatch(c,row["id"],row if row["attempt_id"] else None)
                elif self.gpu_cancel_allowed(row,phase):
                    # A legacy cancel intent must not wait for worker availability.
                    # Preserve the attempt and command for authenticated remote cleanup.
                    c.execute("UPDATE requests SET state='cancelled',message='Cancelled; verified inputs retained',updated_at=? WHERE id=? AND owner=?",(int(time.time()),row["id"],self.owner))

    def gpu_command(self,jid,action):
        """Durable owner intent; HTTP never directly calls the GPU."""
        if action not in ("cancel","retry"):raise ValueError("Invalid GPU action")
        with self.admission(),self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=self.row(c,jid)
            table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_attempts'").fetchone()
            attempt=c.execute("SELECT attempt_id,phase FROM gpu_attempts WHERE job_id=?",(jid,)).fetchone() if table else None
            phase=attempt["phase"] if attempt else None
            if action=="cancel":
                if row["state"]=="cancelled":return {"accepted":True,"action":action}
                if not self.gpu_cancel_allowed(row,phase):
                    raise HTTPException(409,"Cancellation unavailable after GPU upload or scan has started")
                if phase in (None,"new","vps_new"):
                    self._cancel_before_dispatch(c,jid,attempt)
                    return {"accepted":True,"action":action}
                if phase in ("create_intent","staging"):
                    # Retire the local job now; retain the remote cleanup intent.
                    c.execute("UPDATE requests SET state='cancelled',message='Cancelled; verified inputs retained',updated_at=? WHERE id=? AND owner=?",(int(time.time()),jid,self.owner))
            if action=="retry":
                if row["state"]!="failed" or not attempt or attempt["phase"] not in ("failed","failed_clean","vps_failed"):
                    raise HTTPException(409,"Retry requires a confirmed failed GPU attempt")
            old=c.execute("SELECT action FROM gpu_commands WHERE job_id=?",(jid,)).fetchone()
            if old and old["action"]!=action:raise HTTPException(409,"GPU action pending")
            c.execute("INSERT OR IGNORE INTO gpu_commands VALUES (?,?)",(jid,action))
        return {"accepted":True,"action":action}

    def output_list(self,jid):
        with self.connect() as c:
            row=self.row(c,jid)
            if row["state"]!="completed": return []
            return [dict(x) for x in c.execute("SELECT name,size,sha256,media_type FROM outputs WHERE job_id=? ORDER BY name",(jid,))]

    def output_path(self,jid,name):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",name):
            raise HTTPException(404,"Output not found")
        rows=[x for x in self.output_list(jid) if x["name"]==name]
        if not rows: raise HTTPException(404,"Output not found")
        p=self.root/"outputs"/jid/name
        if p.resolve()!=p or not p.is_file() or p.stat().st_nlink!=1 or p.stat().st_size!=rows[0]["size"]:
            raise HTTPException(404,"Verified output unavailable")
        return p,rows[0]

    def transition(self,jid,expected,state,message,progress=None):
        """Internal trusted intake/worker adapter only; never exposed as a browser route."""
        import math
        if state not in TRANSITIONS.get(expected,set()):
            raise ValueError("Illegal request transition")
        if progress is not None and (not isinstance(progress,(int,float)) or isinstance(progress,bool) or not math.isfinite(progress) or not 0<=progress<=100):
            raise ValueError("Invalid progress")
        if not isinstance(message,str) or len(message)>1000:
            raise ValueError("Invalid status message")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=self.row(c,jid)
            if row["state"]!=expected: raise HTTPException(409,"Stale request state")
            c.execute("UPDATE requests SET state=?,message=?,progress=?,updated_at=? WHERE id=? AND owner=?",
                (state,message,progress,int(time.time()),jid,self.owner))
            return self.public(self.row(c,jid))

    def gpu_upload_progress(self,jid,acknowledged,total):
        """Persist confirmed GPU bytes without changing the verified-intake state."""
        if type(acknowledged) is not int or type(total) is not int or not 0<=acknowledged<=total or total<=0:
            raise ValueError("Invalid GPU upload progress")
        progress=100*acknowledged//total
        message=f"GPU uploading: {acknowledged:,} / {total:,} bytes acknowledged"
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if self.row(c,jid)["state"]!="ready":
                raise HTTPException(409,"Stale GPU upload state")
            attempt=c.execute("SELECT phase FROM gpu_attempts WHERE job_id=?",(jid,)).fetchone()
            if not attempt or attempt["phase"]!="staging":
                raise HTTPException(409,"Stale GPU upload attempt")
            c.execute("UPDATE requests SET progress=?,message=?,updated_at=? WHERE id=? AND owner=?",
                      (progress,message,int(time.time()),jid,self.owner))

    def gpu_stage_progress(self,jid,state,progress,message):
        """Update only the existing GPU processing/delivery state."""
        if state not in ("processing","delivering") or (progress is not None and
            (type(progress) is not int or not 0<=progress<=100)):
            raise ValueError("Invalid GPU stage progress")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if self.row(c,jid)["state"]!=state:
                raise HTTPException(409,"Stale GPU stage")
            c.execute("UPDATE requests SET progress=?,message=?,updated_at=? WHERE id=? AND owner=?",
                      (progress,message[:500],int(time.time()),jid,self.owner))

    def intake_progress(self,jid,progress,message):
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if self.row(c,jid)["state"]!="staging":
                raise HTTPException(409,"Stale intake state")
            c.execute("UPDATE requests SET progress=?,message=?,updated_at=? WHERE id=? AND owner=?",
                      (progress,message,int(time.time()),jid,self.owner))

    def publish_verified_outputs(self,jid,artifacts):
        """Internal receiver boundary. Caller must verify media format and keep files immutable.
        Hash and size are independently checked here. No browser can invoke this.
        """
        if not isinstance(artifacts,list) or not 1<=len(artifacts)<=1000:
            raise ValueError("Invalid output manifest")
        with self.connect() as c:
            if self.row(c,jid)["state"]!="delivering":
                raise HTTPException(409,"Request not delivering")
        records=[]
        names=set()
        for item in artifacts:
            name=item["name"]; size=item["size"]; digest=item["sha256"]; media=item["media_type"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",name) or name in names:
                raise ValueError("Invalid output filename")
            if media not in {"video/mp4","application/json","application/zip","text/csv","image/jpeg"} or type(size) is not int or size<=0 or not re.fullmatch(r"[a-f0-9]{64}",digest):
                raise ValueError("Invalid output metadata")
            p=self.root/"outputs"/jid/name
            if p.resolve()!=p or not p.is_file() or p.stat().st_nlink!=1 or p.stat().st_size!=size:
                raise ValueError("Output missing or size mismatch")
            sha=hashlib.sha256()
            with p.open("rb") as f:
                for chunk in iter(lambda:f.read(1024*1024),b""): sha.update(chunk)
            if sha.hexdigest()!=digest:
                raise ValueError("Output digest mismatch")
            names.add(name);records.append((jid,name,size,digest,media))
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if self.row(c,jid)["state"]!="delivering":
                raise HTTPException(409,"Stale delivery state")
            c.executemany("INSERT INTO outputs VALUES (?,?,?,?,?)",records)
            c.execute("UPDATE requests SET state='completed',progress=100,message='Verified outputs received',updated_at=? WHERE id=? AND owner=?",(int(time.time()),jid,self.owner))
            return self.public(self.row(c,jid))
