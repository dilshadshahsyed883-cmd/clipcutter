"""Owner-scoped YouTube proxy settings; credentials are write-only in HTTP responses."""
import ipaddress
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

class Selection(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    enabled:bool
    primary_id:str=Field(default="",pattern=r"^(?:[a-f0-9]{32})?$")
    fallback_id:str=Field(default="",pattern=r"^(?:[a-f0-9]{32})?$")

class ProxyStore:
    def __init__(self,store):
        self.store=store
        with store.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS youtube_proxy_profiles (id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, host TEXT NOT NULL, port INTEGER NOT NULL, username TEXT NOT NULL, password TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS youtube_proxy_selection (id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, primary_id TEXT NOT NULL, fallback_id TEXT NOT NULL)")
    def _selection(self,c):
        r=c.execute("SELECT enabled,primary_id,fallback_id FROM youtube_proxy_selection WHERE id=1").fetchone()
        return {"enabled":bool(r["enabled"]),"primary_id":r["primary_id"],"fallback_id":r["fallback_id"]} if r else {"enabled":False,"primary_id":"","fallback_id":""}
    def public(self):
        with self.store.connect() as c:
            selection=self._selection(c)
            profiles=[dict(r) for r in c.execute("SELECT id,name,host,port,username,(password!='') AS has_password FROM youtube_proxy_profiles ORDER BY name")]
            for p in profiles:p["has_password"]=bool(p["has_password"])
        return {**selection,"profiles":profiles}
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
            password=value.password or (old["password"] if old else "")
            if bool(value.username)!=bool(password):
                raise HTTPException(422,"Provide both proxy username and password, or neither")
            c.execute("INSERT INTO youtube_proxy_profiles VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,host=excluded.host,port=excluded.port,username=excluded.username,password=excluded.password",(pid,name,value.host,value.port,value.username,password))
        return self.public()
    def select(self,value):
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            ids={r[0] for r in c.execute("SELECT id FROM youtube_proxy_profiles")}
            if ((value.enabled and not value.primary_id) or (value.primary_id and value.primary_id not in ids)
                    or (value.fallback_id and value.fallback_id not in ids) or (value.fallback_id and value.fallback_id==value.primary_id)):
                raise HTTPException(422,"Select valid, distinct proxy profiles")
            c.execute("INSERT INTO youtube_proxy_selection VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled,primary_id=excluded.primary_id,fallback_id=excluded.fallback_id",(int(value.enabled),value.primary_id,value.fallback_id))
        return self.public()
    def delete(self,pid):
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("DELETE FROM youtube_proxy_profiles WHERE id=?",(pid,)).rowcount:
                raise HTTPException(404,"Proxy profile not found")
            s=self._selection(c)
            if s["primary_id"]==pid:
                c.execute("UPDATE youtube_proxy_selection SET enabled=0,primary_id='',fallback_id='' WHERE id=1")
            elif s["fallback_id"]==pid:
                c.execute("UPDATE youtube_proxy_selection SET fallback_id='' WHERE id=1")
        return self.public()
    def routes(self):
        with self.store.connect() as c:
            c.execute("BEGIN")
            s=self._selection(c)
            if not s["enabled"]:return [""]
            result=[]
            for pid in (s["primary_id"],s["fallback_id"]):
                if not pid:continue
                p=c.execute("SELECT * FROM youtube_proxy_profiles WHERE id=?",(pid,)).fetchone()
                if p is None:raise RuntimeError("Selected YouTube proxy is missing")
                auth=quote(p["username"],safe="")+":"+quote(p["password"],safe="")+"@" if p["username"] else ""
                url=f"http://{auth}{p['host']}:{p['port']}"
                if url not in result:result.append(url)
            if not result:raise RuntimeError("Selected YouTube proxy is missing")
            return result
