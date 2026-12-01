"""Owner-private defaults for the simplified Clip Extractor web form."""
from typing import Literal
from urllib.parse import urlsplit
from pydantic import Field, field_validator
from .contracts import Strict, JobRequest, Extractor, drive_link

class ExtractorDefaults(Strict):
    output_folder: str | None = Field(default=None,max_length=2048)
    reference_mode: Literal["library","upload","drive"] = "library"
    mode: Literal["reference","manual"] = "reference"
    threshold: float = Field(default=.40,ge=0,le=1)
    scan_quality: Literal["rapid","balanced","thorough"] = "balanced"

    @field_validator("output_folder")
    @classmethod
    def folder(cls,value):
        if value is None:
            return None
        drive_link(value)
        if "/folders/" not in urlsplit(value).path:
            raise ValueError("Output destination must be a Drive folder")
        return value

class DefaultsStore:
    def __init__(self,store):
        self.store=store
        with store.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS extractor_defaults (id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)")

    def get(self):
        with self.store.connect() as c:
            row=c.execute("SELECT settings FROM extractor_defaults WHERE id=1").fetchone()
        return ExtractorDefaults.model_validate_json(row[0]) if row else ExtractorDefaults()

    def save(self,value):
        with self.store.connect() as c:
            c.execute("INSERT INTO extractor_defaults VALUES(1,?) ON CONFLICT(id) DO UPDATE SET settings=excluded.settings",(value.model_dump_json(),))
        return value

class ExtractorPreferences(Strict):
    cut_mode: Literal["accurate","copy","smart"] = "copy"
    include_audio: bool = True

class PreferencesStore:
    """Persist the user's selections separately from GPU/admin defaults."""
    def __init__(self,store):
        self.store=store
        with store.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS extractor_preferences (id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)")

    def get(self):
        with self.store.connect() as c:
            row=c.execute("SELECT settings FROM extractor_preferences WHERE id=1").fetchone()
        return ExtractorPreferences.model_validate_json(row[0]) if row else ExtractorPreferences()

    def save(self,value:ExtractorPreferences):
        with self.store.connect() as c:
            c.execute("INSERT INTO extractor_preferences VALUES(1,?) ON CONFLICT(id) DO UPDATE SET settings=excluded.settings",(value.model_dump_json(),))
        return value

def fixed_request(req:JobRequest):
    """Enforce the new web request policy without rewriting saved jobs."""
    if not isinstance(req.settings,Extractor):
        return req
    data=req.model_dump()
    data["settings"].update(gpu_clip_extraction=False,stitched=False,
        include_audio=req.settings.include_audio and req.input.source_kind!="youtube",quality=100,max_short_side=0,
        framing="whole",minimum_ms=None,maximum_ms=None)
    return JobRequest.model_validate(data)
