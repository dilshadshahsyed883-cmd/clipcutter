"""Owner-scoped YouTube proxy settings; credentials are write-only in HTTP responses."""
import ipaddress
import httpx
import re
from urllib.parse import quote
from uuid import uuid4
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

class Profile(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    id:str=Field(default="",pattern=r"^(?:[a-f0-9]{32})?$")
    name:str=Field(min_length=1,max_length=80)
    host:str=Field(min_length=1,max_length=253)
    port:int=Field(ge=1,le=65535)
    username:str=Field(default="",max_length=255)
    password:str=Field(default="",max_length=512)
    @field_validator("host")
    @classmethod
    def valid_host(cls,v):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*",v) or v.endswith(".") or "." not in v:
            raise ValueError("Invalid proxy host")
        try: ip=ipaddress.ip_address(v)
        except ValueError:
            if v.lower().endswith((".local",".localhost",".internal",".lan",".home")) or re.fullmatch(r"[0-9.]+",v):
                raise ValueError("Use a public proxy host")
        else:
            if not ip.is_global:raise ValueError("Use a public proxy host")
        return v
    @field_validator("name","username","password")
    @classmethod
    def valid_text(cls,v):
        if any(ord(c)<32 or ord(c)==127 for c in v):raise ValueError("Invalid characters")
        return v

class ProxyStore:
    def __init__(self,store):
        self.store=store
        with store.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS youtube_proxy_profiles (id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, host TEXT NOT NULL, port INTEGER NOT NULL, username TEXT NOT NULL, password TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS youtube_proxy_selection (id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, primary_id TEXT NOT NULL, fallback_id TEXT NOT NULL)")
    def _active(self,c):
        # Preserve previous primary selection; migrate older disabled profiles too.
        row=c.execute("SELECT primary_id FROM youtube_proxy_selection WHERE id=1").fetchone()
        if row and c.execute("SELECT 1 FROM youtube_proxy_profiles WHERE id=?",(row[0],)).fetchone():
            return row[0]
        row=c.execute("SELECT id FROM youtube_proxy_profiles ORDER BY rowid LIMIT 1").fetchone()
        return row[0] if row else ""
    def _set_active(self,c,pid):
        # Retain old storage schema for rollback compatibility; no disable/fallback UI.
        c.execute("INSERT INTO youtube_proxy_selection VALUES(1,1,?,'') ON CONFLICT(id) DO UPDATE SET enabled=1,primary_id=excluded.primary_id,fallback_id=''",(pid,))
    def public(self):
        with self.store.connect() as c:
            c.execute("BEGIN")
            active=self._active(c)
            profiles=[dict(r) for r in c.execute("SELECT id,name,host,port,username,(password!='') AS has_password FROM youtube_proxy_profiles ORDER BY name")]
            for p in profiles:p["has_password"]=bool(p["has_password"])
        return {"active_id":active,"profiles":profiles}
    def save(self,value):
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT * FROM youtube_proxy_profiles WHERE id=?",(value.id,)).fetchone() if value.id else None
            if value.id and not old:raise HTTPException(404,"Proxy profile not found")
            pid=value.id or uuid4().hex
            name=value.name.strip()
            if not name:raise HTTPException(422,"Proxy name required")
            if c.execute("SELECT 1 FROM youtube_proxy_profiles WHERE name=? AND id!=?",(name,pid)).fetchone():
                raise HTTPException(409,"Proxy profile name already exists")
            if not old and c.execute("SELECT count(*) FROM youtube_proxy_profiles").fetchone()[0]>=20:
                raise HTTPException(409,"Proxy profile limit reached")
            active=self._active(c)
            password=value.password or (old["password"] if old else "")
            if bool(value.username)!=bool(password):
                raise HTTPException(422,"Provide both proxy username and password, or neither")
            c.execute("INSERT INTO youtube_proxy_profiles VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,host=excluded.host,port=excluded.port,username=excluded.username,password=excluded.password",(pid,name,value.host,value.port,value.username,password))
            self._set_active(c,active or pid)
        return self.public()
    def activate(self,pid):
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("SELECT 1 FROM youtube_proxy_profiles WHERE id=?",(pid,)).fetchone():
                raise HTTPException(404,"Proxy profile not found")
            self._set_active(c,pid)
        return self.public()
    def delete(self,pid):
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("DELETE FROM youtube_proxy_profiles WHERE id=?",(pid,)).rowcount:
                raise HTTPException(404,"Proxy profile not found")
            self._set_active(c,self._active(c))
        return self.public()
    def connection(self,pid=None):
        with self.store.connect() as c:
            c.execute("BEGIN")
            p=c.execute("SELECT * FROM youtube_proxy_profiles WHERE id=?",(pid if pid is not None else self._active(c),)).fetchone()
            if not p:
                raise RuntimeError("No active YouTube proxy; add a proxy in GPU Config")
            auth=quote(p["username"],safe="")+":"+quote(p["password"],safe="")+"@" if p["username"] else ""
            return p["name"],f"http://{auth}{p['host']}:{p['port']}"
    def routes(self):
        return [self.connection()[1]]
    def test(self,pid):
        try:
            _,url=self.connection(pid)
        except RuntimeError:
            raise HTTPException(404,"Proxy profile not found") from None
        try:
            with httpx.Client(proxy=url,trust_env=False,follow_redirects=False,timeout=10) as client:
                with client.stream("GET","https://api.ipify.org") as response:
                    response.raise_for_status()
                    data=b""
                    for chunk in response.iter_bytes():
                        data+=chunk
                        if len(data)>128:raise ValueError("Invalid IP response")
            address=ipaddress.ip_address(data.decode("ascii").strip())
            if not address.is_global:raise ValueError("Invalid IP response")
            return {"ok":True,"exit_ip":str(address)}
        except (httpx.HTTPError,ValueError,UnicodeError,OSError):
            raise HTTPException(502,"Proxy test failed; verify proxy connectivity and credentials") from None
