import logging

from fastapi import FastAPI

from app.config import get_settings
from app.models.retell import HealthResponse
from app.routes.clients import router as clients_router
from app.routes.reminders import router as reminders_router
from app.routes.webhook import router as webhook_router
from app.routes.weekly_reports import router as weekly_reports_router

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")


def create_app() -> FastAPI:
    get_settings()
    application = FastAPI(title="Retell email automation", version="0.1.0")
    application.include_router(webhook_router)
    application.include_router(clients_router)
    application.include_router(weekly_reports_router)
    application.include_router(reminders_router)

    @application.get("/health")
    def health() -> HealthResponse:
        return HealthResponse(status="ok")

    return application


app = create_app()
