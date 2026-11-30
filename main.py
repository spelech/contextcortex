"""
ContextCortex Main Application Server.
Provides FastAPI entrypoint, ASGI Authentication Middleware (MCP 2026-07-28 RFC 9728),
Static Admin UI mounting, FastMCP SSE / Streamable HTTP routing, and container cold-start resilience.
"""

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import sys
import threading


def _apply_frozen_bundle_defaults() -> None:
    """
    Sets data path defaults for the frozen (PyInstaller) Windows portable bundle.
    Without them, module defaults resolve inside the read-only _internal folder
    or to container paths such as /app/data and /docs (C:\\app\\data, C:\\docs).
    Must run before any app.* module is imported, because those modules read
    the paths at import time. Explicit environment values always win.
    """
    if not getattr(sys, "frozen", False):
        return
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    data_dir = os.path.abspath(os.getenv("DATA_DIR") or os.path.join(exe_dir, "data"))
    os.environ["DATA_DIR"] = data_dir
    os.environ.setdefault("VAULT_PATH", os.path.join(data_dir, "docs"))
    os.environ.setdefault("CACHE_DB_PATH", os.path.join(data_dir, "index_cache.db"))
    os.environ.setdefault("VECTOR_STORE_STORAGE_PATH", os.path.join(data_dir, "vector_storage"))
    os.environ.setdefault("TMP_REPOS_DIR", os.path.join(data_dir, "tmp_repos"))
    # The portable bundle does not include FastEmbed/ONNX, so embeddings must use the API gateway.
    os.environ.setdefault("EMBEDDING_PROVIDER", "api")
    # "localhost" listens on both loopback addresses (127.0.0.1 and ::1), never on other interfaces.
    # Windows resolves localhost to ::1 first; an IPv4-only listener adds ~200 ms per connection.
    os.environ.setdefault("HOST", "localhost")
    # tree-sitter-language-pack loads grammar DLLs from its cache folder (default:
    # %LOCALAPPDATA%\tree-sitter-language-pack). Endpoint protection often blocks
    # DLLs there, and offline machines cannot download them. The build script
    # pre-fetches the grammars into .\grammars next to the exe; use that folder.
    os.environ.setdefault("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", os.path.join(exe_dir, "grammars"))
    os.makedirs(os.environ["VAULT_PATH"], exist_ok=True)


_apply_frozen_bundle_defaults()

# Configure logging before the app.* imports, so their import-time log lines are kept.
# Do not use logging.basicConfig(): app.services.logger puts the diagnostic ring buffer
# on the root logger, so basicConfig() would do nothing and INFO lines would be lost.
from app.services.logger import configure_application_logging  # noqa: E402

configure_application_logging()

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as admin_router
from app.mcp.mcp_server import mcp_server
from app.services.auth import (
    AuthenticationError,
    ForbiddenError,
    get_auth_service,
    set_current_auth_context,
)
from app.services.database import init_db, check_db_readiness
from app.services.listen_sockets import run_server
import app.services.indexing as indexer
from app.services.indexing import run_full_indexing, VAULT_PATH
from app.services.poller import start_poller_daemon, stop_poller_daemon
from app.services.vector_store.manager import VectorStoreManager

logger = logging.getLogger("contextcortex")


class McpNotificationFilter(logging.Filter):
    """Filters out premature MCP notification warnings caused by client race conditions."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "Failed to validate notification" in msg and "notifications/roots/list_changed" in msg:
            return False
        return True


logging.getLogger().addFilter(McpNotificationFilter())
logging.getLogger("mcp").addFilter(McpNotificationFilter())


def init_application_database() -> None:
    """
    Initializes database schema, seeds default configurations,
    and bootstraps initial admin API credentials if configured.
    """
    try:
        from app.services.database.portable_postgres import bootstrap_portable_postgres_if_needed
        bootstrap_portable_postgres_if_needed()
    except Exception as pg_err:
        logger.warning(f"Portable PostgreSQL bootstrap skipped or failed: {pg_err}")

    try:
        init_db(VAULT_PATH)
        admin_initial_key = os.getenv("ADMIN_INITIAL_KEY")
        if admin_initial_key:
            auth_service = get_auth_service()
            key = auth_service.bootstrap_admin_key(admin_initial_key)
            if key and key.secret_key:
                logger.info(f"Admin API key initialized successfully (prefix: {key.key_prefix})")
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")


# Initialize database on module load
init_application_database()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager handling startup indexing, polling daemons, and clean shutdown."""
    indexer.main_event_loop = asyncio.get_running_loop()
    logger.info("ContextCortex Server starting up...")

    # Ensure database connection & bootstrapping is verified on startup
    init_application_database()

    def _startup_background_tasks() -> None:
        try:
            VectorStoreManager.get_vector_store()
        except Exception as vs_err:
            logger.error(f"Startup vector store initialization error: {vs_err}")
        run_full_indexing()

    try:
        threading.Thread(target=_startup_background_tasks, daemon=True, name="cc-startup-init").start()
    except Exception as e:
        logger.error(f"Startup indexing error: {e}")

    try:
        start_poller_daemon()
    except Exception as e:
        logger.error(f"Startup poller daemon error: {e}")

    if hasattr(mcp_server.session_manager, "_has_started"):
        mcp_server.session_manager._has_started = False

    async with mcp_server.session_manager.run():
        yield

    if hasattr(mcp_server.session_manager, "_has_started"):
        mcp_server.session_manager._has_started = False

    logger.info("ContextCortex Server shutting down...")
    try:
        stop_poller_daemon()
    except Exception as e:
        logger.error(f"Shutdown poller daemon error: {e}")

    try:
        VectorStoreManager.reset_instance()
    except Exception:
        pass

    try:
        from app.services.database.portable_postgres import PortablePostgresManager
        PortablePostgresManager.get_instance().stop()
    except Exception:
        pass


class McpPingMiddleware:
    """
    Lightweight MCP JSON-RPC ping interceptor.
    Bypasses SSE stream allocation, AnyIO task groups, and session memory accumulation
    when clients (e.g. ModelContextGateway) ping the server for liveness verification.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        path = scope.get("path", "").rstrip("/") or "/"
        has_session_id = b"session_id=" in scope.get("query_string", b"")

        if path == "/sse" and method in ("POST", "DELETE") and not has_session_id:
            scope = dict(scope)
            scope["path"] = "/mcp"
            scope["raw_path"] = b"/mcp"
            path = "/mcp"

        # Check if request targets an MCP endpoint with POST (standalone probe without active SSE session)
        if method == "POST" and not has_session_id and path in ("/mcp", "/sse", "/messages", ""):
            body = b""
            more_body = True
            while more_body:
                message = await receive()
                body += message.get("body", b"")
                more_body = message.get("more_body", False)

            if b"ping" in body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("method") == "ping":
                        req_id = payload.get("id")
                        response_body = json.dumps({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {},
                        }).encode("utf-8")
                        await send({
                            "type": "http.response.start",
                            "status": 200,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"cache-control", b"no-cache, no-transform"),
                                (b"content-length", str(len(response_body)).encode("latin1")),
                            ],
                        })
                        await send({
                            "type": "http.response.body",
                            "body": response_body,
                        })
                        return
                except Exception:
                    pass

            # Not a ping: replay buffered body to downstream app
            body_consumed = False

            async def replay_receive():
                nonlocal body_consumed
                if not body_consumed:
                    body_consumed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await self.app(scope, replay_receive, send)
            return

        await self.app(scope, receive, send)


class AuthMiddleware:
    """
    ASGI Authentication Middleware enforcing Bearer token / API key security
    when AUTH_ENABLED=true, while allowing public access to metadata, health,
    webhooks, and static frontend assets.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        # Public bypass routes
        if (
            path == "/.well-known/oauth-protected-resource"
            or path == "/health"
            or path == "/healthz"
            or path == "/ready"
            or path == "/readiness"
            or path == "/health/ready"
            or path == "/healthz/ready"
            or path == "/"
            or path == "/favicon.svg"
            or path == "/favicon.ico"
            or path.startswith("/assets")
            or (path.startswith("/admin") and not path.startswith("/admin/api"))
            or path.startswith("/api/webhooks")
        ):
            await self.app(scope, receive, send)
            return

        auth_service = get_auth_service()
        if not auth_service.is_auth_enabled():
            bypass_ctx = auth_service.authenticate_token(None)
            set_current_auth_context(bypass_ctx)
            try:
                await self.app(scope, receive, send)
            finally:
                set_current_auth_context(None)
            return

        headers = dict(scope.get("headers", []))
        auth_header = headers.get(b"authorization", b"").decode("latin1")

        try:
            auth_ctx = auth_service.authenticate_token(auth_header)
            set_current_auth_context(auth_ctx)
            try:
                await self.app(scope, receive, send)
            finally:
                set_current_auth_context(None)
        except AuthenticationError as e:
            resource_indicator = auth_service.resource_indicator
            res_meta = f"{resource_indicator}/.well-known/oauth-protected-resource"
            www_auth = f'Bearer error="invalid_token", error_description="{str(e)}", resource_metadata="{res_meta}"'
            body = json.dumps({"detail": str(e), "error": "Unauthorized"}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", www_auth.encode("latin1")),
                    (b"content-length", str(len(body)).encode("latin1")),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": body,
            })
        except ForbiddenError as e:
            body = json.dumps({"detail": str(e), "error": "Forbidden"}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("latin1")),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": body,
            })


app = FastAPI(title="ContextCortex", version="2.28.11", lifespan=lifespan)  # x-release-please-version
app.add_middleware(AuthMiddleware)
app.add_middleware(McpPingMiddleware)

# Include API routes
app.include_router(admin_router)


@app.get("/")
async def root_redirect():
    return RedirectResponse(url="/admin/")


def _resolve_static_www_dir() -> str:
    import sys
    candidates = []
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            meipass = getattr(sys, "_MEIPASS")
            candidates.extend([
                os.path.join(meipass, "frontend", "dist"),
                os.path.join(meipass, "www"),
            ])
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.extend([
            os.path.join(exe_dir, "frontend", "dist"),
            os.path.join(exe_dir, "www"),
        ])
    candidates.extend(["frontend/dist", "www"])

    for cand in candidates:
        if os.path.exists(os.path.join(cand, "index.html")) and os.path.exists(os.path.join(cand, "assets")):
            return cand
    for cand in candidates:
        if os.path.exists(os.path.join(cand, "index.html")):
            return cand
    return "www"


www_dir = _resolve_static_www_dir()
assets_dir = os.path.join(www_dir, "assets")

if os.path.exists(www_dir):
    app.mount("/admin", StaticFiles(directory=www_dir, html=True), name="admin")
if os.path.exists(assets_dir):
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")


def _favicon_path(name: str):
    """The favicon from the built UI, else from frontend/public (a source checkout has no built UI)."""
    for folder in (www_dir, os.path.join("frontend", "public")):
        path = os.path.join(folder, name)
        if os.path.exists(path):
            return path
    return None


@app.get("/favicon.svg")
async def favicon_svg():
    svg_path = _favicon_path("favicon.svg")
    if svg_path:
        return FileResponse(svg_path, media_type="image/svg+xml")
    return JSONResponse(status_code=404, content={"detail": "Favicon not found"})


@app.get("/favicon.ico")
async def favicon_ico():
    ico_path = _favicon_path("favicon.ico")
    if ico_path:
        return FileResponse(ico_path)
    svg_path = _favicon_path("favicon.svg")
    if svg_path:
        return FileResponse(svg_path, media_type="image/svg+xml")
    return JSONResponse(status_code=404, content={"detail": "Favicon not found"})


# Mount FastMCP SSE and Streamable HTTP endpoints
for route in mcp_server.sse_app().routes:
    app.routes.append(route)

for route in mcp_server.streamable_http_app().routes:
    app.routes.append(route)


@app.get("/health")
@app.get("/healthz")
async def health():
    return JSONResponse(
        content={
            "status": "healthy",
            "protocolVersion": "2026-07-28",
            "server": "contextcortex",
        },
        headers={"Cache-Control": "no-cache, no-transform"},
    )


@app.get("/ready")
@app.get("/readiness")
@app.get("/health/ready")
@app.get("/healthz/ready")
async def readiness():
    try:
        is_ready, db_info = await asyncio.to_thread(check_db_readiness)
    except Exception as e:
        logger.warning(f"Readiness check unhandled exception: {e}")
        is_ready = False
        db_info = {"status": "error", "type": "unknown"}

    migration_msg = VectorStoreManager.get_migration_status()
    if migration_msg:
        return JSONResponse(
            status_code=503,
            content={
                "status": "migrating",
                "migration": migration_msg,
                "protocolVersion": "2026-07-28",
                "server": "contextcortex",
                "database": db_info,
            },
            headers={"Cache-Control": "no-cache, no-transform"},
        )

    if is_ready:
        return JSONResponse(
            status_code=200,
            content={
                "status": "ready",
                "protocolVersion": "2026-07-28",
                "server": "contextcortex",
                "database": db_info,
            },
            headers={"Cache-Control": "no-cache, no-transform"},
        )
    else:
        return JSONResponse(
            status_code=503,
            content={
                "status": "not_ready",
                "protocolVersion": "2026-07-28",
                "server": "contextcortex",
                "database": db_info,
                "error": "Required database schema or metadata unavailable",
            },
            headers={"Cache-Control": "no-cache, no-transform"},
        )


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port_str = os.getenv("PORT", "3000")
    port = int(port_str) if port_str.isdigit() else 3000
    run_server(app, host=host, port=port)
