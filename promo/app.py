"""HTTP API (FastAPI).  Endpoints are deliberately thin: validate -> call service."""

import hmac
import os
import time
from contextlib import asynccontextmanager
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .models import CartIn, RuleSetIn
from .service import PromoService, ServiceError
from .store import Store, wait_for_db


def create_app(service: Optional[PromoService] = None) -> FastAPI:
    owns_store = service is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if owns_store:
            dsn = os.environ["DATABASE_URL"]
            wait_for_db(dsn)
            store = Store(dsn, pool_max=int(os.environ.get("POOL_MAX", "20")))
            store.open()
            store.init_schema()
            app.state.service = PromoService(store, hold_seconds=int(os.environ.get("HOLD_SECONDS", "900")))
        else:
            app.state.service = service
        yield
        if owns_store:
            app.state.service.store.close()

    app = FastAPI(title="Promotion & pricing engine", version="1.0", lifespan=lifespan)
    admin_token = os.environ.get("ADMIN_TOKEN", "dev-admin-token")

    @app.middleware("http")
    async def server_time(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Server-Time-Ms"] = f"{(time.perf_counter() - started) * 1000:.2f}"
        return response

    def svc(request: Request) -> PromoService:
        return request.app.state.service

    Svc = Annotated[PromoService, Depends(svc)]

    def require_admin(x_admin_token: Annotated[Optional[str], Header()] = None) -> None:
        if not x_admin_token or not hmac.compare_digest(x_admin_token, admin_token):
            raise HTTPException(401, "missing or wrong X-Admin-Token")

    Admin = Depends(require_admin)

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, e: ServiceError) -> JSONResponse:
        return JSONResponse({"error": e.code, "message": e.message, **e.extra}, status_code=e.status)

    # -- health ---------------------------------------------------------------
    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(s: Svc) -> dict:
        s.store.ping()
        return {"status": "ready", "ruleset_version": s.store.current_version()}

    # -- rule sets (marketing) ------------------------------------------------
    @app.post("/rulesets", status_code=201, dependencies=[Admin])
    def publish(body: RuleSetIn, s: Svc) -> dict:
        return s.publish(body)

    @app.get("/rulesets/current")
    def current(s: Svc) -> dict:
        return s.get_ruleset(None)

    @app.get("/rulesets/{version}")
    def ruleset(version: int, s: Svc) -> dict:
        return s.get_ruleset(version)

    # -- quotes ---------------------------------------------------------------
    @app.post("/quotes", status_code=201)
    def create_quote(cart: CartIn, s: Svc) -> dict:
        return s.quote(cart)

    @app.get("/quotes/{quote_id}")
    def get_quote(quote_id: str, s: Svc) -> dict:
        return s.get_quote(quote_id)

    @app.get("/quotes/{quote_id}/replay")
    def replay(quote_id: str, s: Svc) -> dict:
        return s.replay(quote_id)

    @app.get("/quotes/{quote_id}/refund")
    def refund(quote_id: str, s: Svc, lines: Annotated[str, Query(description="comma separated line_ids")]) -> dict:
        return s.refund(quote_id, [x for x in lines.split(",") if x])

    @app.post("/quotes/{quote_id}/redeem", status_code=201)
    def redeem(quote_id: str, s: Svc) -> JSONResponse:
        status, body = s.redeem(quote_id)
        return JSONResponse(body, status_code=status)

    # -- orders ---------------------------------------------------------------
    @app.get("/orders/{order_id}")
    def get_order(order_id: str, s: Svc) -> dict:
        return s.get_order(order_id)

    @app.post("/orders/{order_id}/confirm")
    def confirm(order_id: str, s: Svc) -> dict:
        return s.confirm(order_id)

    @app.post("/orders/{order_id}/abandon")
    def abandon(order_id: str, s: Svc) -> dict:
        return s.abandon(order_id)

    # -- what-if --------------------------------------------------------------
    @app.post("/simulations", dependencies=[Admin])
    def simulate(
        body: RuleSetIn, s: Svc,
        limit: Annotated[int, Query(ge=1, le=5000)] = 1000,
        source: Annotated[str, Query(pattern="^(orders|quotes)$")] = "orders",
    ) -> dict:
        return s.simulate(body, limit, source)

    return app


def app_factory() -> FastAPI:  # uvicorn --factory promo.app:app_factory
    return create_app()
