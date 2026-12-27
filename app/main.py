"""ASGI entrypoint:  `uvicorn app.main:app`  (also what Vercel runs).

One FastAPI app serves the REST API (/api), the Genie web UI (/) and the MCP endpoint (/mcp). It keeps no state
between requests except the database, so any number of instances can serve it.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Route

from .api import router as api_router
from .chat_api import router as chat_router
from .config import settings
from .db import SessionLocal, init_db
from .errors import ServiceError
from .mcp_server import McpEndpoint
from .seed import seed_database
from .services import auth

log = logging.getLogger("twiggy")
STATIC = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with SessionLocal() as db:
        log.info("dataset: %s", seed_database(db))
        if settings.seed_demo_users:
            auth.ensure_demo_users(db)
    yield


app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")
# CORS wraps the API and /mcp alike, so browser-based MCP clients (e.g. the Inspector) can connect.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["Mcp-Session-Id", "WWW-Authenticate"], max_age=600)


@app.exception_handler(ServiceError)
async def _service_error(_req: Request, e: ServiceError):
    return JSONResponse(status_code=e.status, content=e.payload())


@app.get("/healthz")
def healthz():
    return {"ok": True}


app.include_router(api_router)
app.include_router(chat_router)
_mcp = McpEndpoint()
for _path in ("/mcp", "/mcp/"):   # both spellings, without a redirect (MCP clients don't all follow one)
    app.router.routes.append(Route(_path, _mcp, methods=["GET", "POST", "DELETE"]))


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
