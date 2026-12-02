"""ASGI entry point: ``uvicorn loglens.api.main:app`` (configuration via LOGLENS_* environment variables)."""

from .app import create_app

app = create_app()
