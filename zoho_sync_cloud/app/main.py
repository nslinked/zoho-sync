import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .config import Settings, get_settings
from .mcp_adapter import Runtime, build_mcp_server
from .repository import PostgresRepository
from .service import PaymentService
from .zoho import ZohoClient

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    repository_factory=None,
    zoho_factory=None,
    validate_settings: bool = True,
) -> FastAPI:
    settings = settings or get_settings()
    runtime_box: dict[str, Runtime] = {}

    def get_runtime() -> Runtime:
        runtime = runtime_box.get("runtime")
        if runtime is None:
            from .errors import ServiceUnavailableError

            raise ServiceUnavailableError("Service is starting. Try again.")
        return runtime

    mcp_server = build_mcp_server(get_runtime, settings)
    mcp_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=settings.mcp_json_response,
        stateless_http=settings.mcp_stateless_http,
        host=settings.host,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if validate_settings:
            settings.validate_runtime(require_zoho=(zoho_factory is None))

        repository = (
            repository_factory(settings)
            if repository_factory
            else PostgresRepository(settings.database_url)
        )
        await repository.connect()

        zoho = zoho_factory(settings) if zoho_factory else ZohoClient(settings)
        if hasattr(zoho, "start"):
            await zoho.start()

        runtime = Runtime(
            settings=settings,
            repository=repository,
            zoho=zoho,
            service=PaymentService(repository, zoho, settings),
        )
        runtime_box["runtime"] = runtime
        app.state.runtime = runtime
        try:
            # MCP's Streamable HTTP app owns a session manager that must run
            # inside the parent FastAPI lifespan when the app is mounted.
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        finally:
            runtime_box.pop("runtime", None)
            if hasattr(zoho, "aclose"):
                await zoho.aclose()
            await repository.close()

    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.environment != "production" else None,
        redoc_url=None,
    )

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "service": settings.app_name}

    @app.get("/readyz")
    async def readyz():
        runtime = runtime_box.get("runtime")
        if runtime is None:
            return JSONResponse({"status": "starting"}, status_code=503)
        try:
            await runtime.repository.ping()
        except Exception:
            logger.exception("Readiness check failed")
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return {"status": "ready"}

    # The MCP Streamable HTTP app owns /mcp and any auth metadata routes.
    # Health routes are declared above so they match before this root mount.
    app.mount("/", mcp_app)
    return app


app = create_app()
