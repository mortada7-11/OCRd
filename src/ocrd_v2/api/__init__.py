"""OCRd HTTP API (FastAPI)."""

from .app import ApiSettings, create_app
from .auth import require_scope

__all__ = ["ApiSettings", "create_app", "require_scope"]
