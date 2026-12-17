from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import (  # noqa: F401
    context,
    documents,
    library,
    providers,
    sample,
    tasks,
    websearch,
)
from .db import ROOT

app = FastAPI(title="Writer", lifespan=tasks.lifespan)
app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
)


@app.middleware("http")
async def local(request: Request, call_next):
    if (
        request.method not in ("GET", "HEAD")
        and (origin := request.headers.get("origin"))
        and origin
        not in {
            f"http://{request.headers.get('host')}",
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        }
    ):
        return JSONResponse({"detail": "仅允许本地访问"}, status_code=403)
    return await call_next(request)


for module in (documents, providers, context, tasks, library, websearch):
    app.include_router(module.router, prefix="/api/v1")

dist = ROOT / "frontend" / "dist"
if dist.exists():
    app.mount("/", StaticFiles(directory=dist, html=True), name="frontend")
