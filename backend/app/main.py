from fastapi import FastAPI

from app.api.v1.auth import router as auth_router
from app.api.v1.routes import router as v1_router


def create_app() -> FastAPI:
    app = FastAPI(title="Planr API", version="0.1.0")
    app.include_router(v1_router)
    app.include_router(auth_router)
    return app


app = create_app()
