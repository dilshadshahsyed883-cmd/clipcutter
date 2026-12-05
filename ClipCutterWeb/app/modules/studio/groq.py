"""Private Groq speech-to-text configuration for ClipCutter Web."""
import os

import httpx
from fastapi import HTTPException

GROQ_API = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "whisper-large-v3-turbo"
MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")


class GroqConfigStore:
    """Write-only API-key storage in the existing owner-private mode-0600 DB."""

    def __init__(self, store):
        self.store = store
        with store.connect() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS groq_config (
                id INTEGER PRIMARY KEY CHECK(id=1),
                api_key TEXT NOT NULL,
                model TEXT NOT NULL
            )""")

    def snapshot(self):
        with self.store.connect() as con:
            row = con.execute("SELECT api_key,model FROM groq_config WHERE id=1").fetchone()
        key = row["api_key"] if row else ""
        model = row["model"] if row else DEFAULT_MODEL
        return key or os.getenv("GROQ_API_KEY", ""), model

    def public(self):
        key, model = self.snapshot()
        return {"api_key_configured": bool(key), "model": model, "models": list(MODELS)}

    def save(self, data):
        if not isinstance(data, dict) or set(data) - {"api_key", "model", "clear_api_key"}:
            raise HTTPException(422, "Invalid Groq configuration")
        key = data.get("api_key", "")
        model = data.get("model", DEFAULT_MODEL)
        clear = data.get("clear_api_key", False)
        if (not isinstance(key, str) or len(key) > 512 or
                (key and (len(key) < 20 or any(ord(ch) < 33 or ord(ch) > 126 for ch in key))) or
                model not in MODELS or type(clear) is not bool):
            raise HTTPException(422, "Check the Groq API key and transcription model")
        if clear and key:
            raise HTTPException(422, "Clear the saved key or enter a new key, not both")
        with self.store.admission(), self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT api_key FROM groq_config WHERE id=1").fetchone()
            old_key = row["api_key"] if row else ""
            saved_key = "" if clear else key or old_key
            con.execute("""INSERT INTO groq_config VALUES(1,?,?)
                ON CONFLICT(id) DO UPDATE SET api_key=excluded.api_key,model=excluded.model""",
                (saved_key, model))
        return self.public()


def test_connection(api_key, model):
    if model not in MODELS:
        raise HTTPException(422, "Unsupported Groq transcription model")
    if not isinstance(api_key, str) or not api_key:
        raise HTTPException(409, "Add a Groq API key in GPU Config first")
    try:
        with httpx.Client(timeout=httpx.Timeout(12, connect=5), follow_redirects=False, trust_env=False) as client:
            response = client.get(GROQ_API + "/models",
                                  headers={"Authorization": "Bearer " + api_key,
                                           "Accept": "application/json"})
        if response.status_code in (401, 403):
            raise HTTPException(422, "Groq rejected the API key")
        if response.status_code != 200:
            raise HTTPException(502, "Groq API connection check failed")
        try:
            payload = response.json()
        except ValueError:
            raise HTTPException(502, "Groq returned an invalid models response") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise HTTPException(502, "Groq returned an invalid models response")
        return {"ok": True, "model": model, "message": "Groq API connection successful"}
    except httpx.HTTPError:
        raise HTTPException(502, "Could not connect to Groq API") from None
