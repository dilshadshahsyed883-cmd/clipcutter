"""Independent ClipCutter Web foundation."""
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from app.auth import Principal, current_principal, admin_principal
from app.config import load_settings
from app.modules.admin.security import COOKIE, SESSION_COOKIE_MAX_AGE
from app.modules.admin.routes import router as admin_router
from app.modules.dashboard.routes import router as dashboard_router
from app.modules.studio.routes import router as studio_router
from app.modules.studio.gpu import router as gpu_router
from app.modules.studio.transcripts import router as transcript_router

ROOT = Path(__file__).parent
templates = Jinja2Templates(directory=str(ROOT / "templates"))

def create_app():
    app = FastAPI(title="ClipCutter Web", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = load_settings()
    app.state.identity_resolver = None
    app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")
    app.include_router(admin_router)
    app.include_router(dashboard_router)
    app.include_router(studio_router)
    app.include_router(gpu_router)
    app.include_router(transcript_router)

    @app.middleware("http")
    async def renew_cookie(request: Request, call_next):
        response = await call_next(request)
        token = getattr(request.state, "clipcutter_authenticated_token", None)
        if token and response.status_code < 400 and not any(
            v.startswith(COOKIE + "=") for v in response.headers.getlist("set-cookie")
        ):
            response.set_cookie(COOKIE, token, max_age=SESSION_COOKIE_MAX_AGE,
                                secure=True, httponly=True, samesite="lax", path="/")
        if not request.url.path.startswith(("/static/", "/dashboard/assets/")):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/healthz")
    async def health():
        return {"ok": True, "service": "clipcutter-web"}

    @app.get("/")
    async def home(_: Principal = Depends(current_principal)):
        return RedirectResponse("/dashboard", status_code=303)

    @app.get("/api/v1/session")
    async def session(principal: Principal = Depends(current_principal)):
        return {"username": principal.username, "is_admin": principal.is_admin,
                "clipcutter_granted": True}

    def studio(request, principal, key, title, description):
        return templates.TemplateResponse(request=request, name="page.html", context={
            "principal": principal, "page": {"area": "studio", "key": key, "title": title,
                                             "description": description}})

    @app.get("/studio/extractor")
    async def extractor(request: Request, principal: Principal = Depends(current_principal)):
        return studio(request, principal, "extractor", "Clip Extractor", "Extract clips from source videos.")

    # Retired module: preserve the installed deployment guard authentication check.
    @app.get("/studio/analyzer", include_in_schema=False)
    async def retired_analyzer(_: Principal = Depends(current_principal)):
        raise HTTPException(status_code=404, detail="Not Found")

    @app.get("/studio/transcript-extractor")
    async def transcript_extractor(request: Request, principal: Principal = Depends(current_principal)):
        return studio(request, principal, "transcript", "Transcript Extractor",
                      "Download YouTube audio and create a timestamped Groq transcript.")

    @app.get("/studio/gpu-config")
    async def gpu_config(request: Request, principal: Principal = Depends(admin_principal)):
        return studio(request, principal, "gpu", "GPU Config", "Configure the dedicated ClipCutter GPU worker.")

    return app

app = create_app()
