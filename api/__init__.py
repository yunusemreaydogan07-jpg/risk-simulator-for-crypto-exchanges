"""DemoBorsa read-only HTTP API (FastAPI): health, prices, metrics, risk views (FR-8.1, NFR-12)."""

from api.app import create_app

__all__ = ["create_app"]
