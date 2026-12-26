"""Web console route serving the static HTML interface at GET /."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

STATIC_DIR = Path(__file__).resolve().parents[2] / "web" / "static"

router = APIRouter(tags=["Web Console"])


@router.get("/", response_class=FileResponse, include_in_schema=False)
def serve_web_console() -> FileResponse:
    """Serve the VNA Middleware single-page HTML console."""
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")
