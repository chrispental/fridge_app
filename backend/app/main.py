"""FastAPI application entry point."""
import logging
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .browser_guard import LocalBrowserGuard
from .config import settings
from .database import engine
from .migrations import run_migrations
from .routers import export, health, inventory, meals, plans, preferences, shopping
from .services.blob_storage import get_blob_storage
from .services.plan_jobs import start_worker

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Bring the schema to the latest Alembic revision (creates it from scratch on a
    # fresh database). Per-user rows are created lazily on first request.
    run_migrations(engine)
    logger.info("Auth mode: %s", "supabase" if settings.auth_enabled else "local (single user)")
    if settings.auth_enabled and settings.database_url.startswith("sqlite"):
        logger.warning(
            "SUPABASE_URL is set but DATABASE_URL is SQLite — multi-user data is being "
            "written to a local file. Point DATABASE_URL at the Supabase Postgres pooler."
        )
    get_blob_storage().check()
    stop, worker = start_worker()
    try:
        async with AsyncExitStack() as stack:
            if mcp_server is not None:
                await stack.enter_async_context(mcp_app.lifespan(mcp_app))
            yield
    finally:
        stop.set()
        worker.join(timeout=2)


app = FastAPI(
    title="Fridge Meal Assistant",
    version="1.0.0",
    lifespan=lifespan,
)

# Local mode has no login; keep other web pages in the user's browser out of the API.
app.add_middleware(LocalBrowserGuard)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(preferences.router)
app.include_router(inventory.router)
app.include_router(meals.router)
app.include_router(plans.router)
app.include_router(shopping.router)
app.include_router(export.router)

# Mount last, at root, so FastMCP /mcp and resource metadata paths remain canonical.
# Disabled means absent, and enabled misconfiguration fails closed at startup.
mcp_server = None
mcp_app = None
if settings.mcp_enabled:
    from .mcp_server import LocalMcpAppGuard, build_mcp_app
    from .routers import mcp_approvals

    mcp_server, mcp_app = build_mcp_app()
    if settings.mcp_mode == "local":
        # Registered last so local origin checks also precede CORS preflights.
        app.add_middleware(LocalMcpAppGuard)
    app.include_router(mcp_approvals.router)
    app.mount("/", mcp_app)
