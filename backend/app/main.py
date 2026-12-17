"""FastAPI app: JSON API under /api, the static UI at /, OpenAPI docs at /docs."""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .config import APP_DIR, Settings, get_settings
from .deps import Ctx
from .branch import BranchManager
from .ranking import AnthropicLLM, ManualLLM
from .routers import api
from .util import AppError

log = logging.getLogger("santa")
STATIC = APP_DIR / "static"


def create_app(settings: Settings | None = None, llm=None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = db.connect(settings.database_path)
        if settings.seed_on_start and db.is_empty(conn):
            counts = db.load_clean_datasets(conn, settings.clean_data_dir, settings.reference_date,
                                            settings.default_max_shifts, scenario_file=settings.scenario_file)
            log.info("seeded from %s: %s", settings.clean_data_dir, dict(counts))
        the_llm = llm
        if the_llm is None and settings.ai_provider == "manual" and settings.manual_llm_dir:
            the_llm = ManualLLM(settings.manual_llm_dir, settings.model)
        elif the_llm is None and settings.anthropic_api_key:
            the_llm = AnthropicLLM(settings.anthropic_api_key, settings.model, settings.ai_timeout)
        app.state.ctx = Ctx(conn=conn, settings=settings, llm=the_llm, branches=BranchManager(conn, settings.database_path))
        log.info("AI ranking: %s", f"ON ({getattr(the_llm, 'model', 'ai')})" if the_llm else "NOT configured (GenerateRecommendations will refuse)")
        yield
        conn.close()

    app = FastAPI(title="Santa's Staffing Console", version="0.1.0", lifespan=lifespan,
                  description="Sick call-outs -> hard-rule checks -> AI-ranked, explained replacements -> Santa approves.")

    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError):
        ctx = request.app.state.ctx
        with ctx.lock:
            ctx.conn.rollback()
            for b in ctx.branches.conns.values():
                b.rollback()
        return JSONResponse({"error": str(exc), "kind": type(exc).__name__}, status_code=exc.status)

    app.include_router(api.router)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")

    if STATIC.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app()
